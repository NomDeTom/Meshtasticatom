# `sim/` - the Meshtastic mesh simulator and the SF++ set-reconciliation campaign

Operating manual for the research simulator under `sim/`. This documents a **tool**, not a firmware
feature: the repository's house rule (no design, API or wire-format documents in the tree) still
holds, and anything about what SF++ _is_ belongs in the docs repo. What follows is how to drive the
thing.

`sim/meshtasticator/` is vendored upstream and carries its own README.

---

The companion documents: [MECHANICS.md](MECHANICS.md) for how the simulator works from first
principles - nodes, the link matrix, the event loop, collisions and where they cannot happen, and
every firmware-authentic mechanism with the release it is pinned to; [MODEL.md](MODEL.md) for the
arithmetic and the campaign's own definitions; [TRANSPORT.md](TRANSPORT.md) for the firmware
behaviour the transport reproduces; and [TRAPS.md](TRAPS.md) for the ways this tree has produced a
confident wrong number. To drive the tool - worlds, reproduction rules, outputs and recipes - start
with [the simulator user guide](../docs/sim-user-guide.md).

**Start with MECHANICS.md** if you are reading a result and are not sure what produced it.

## 1. What it is, and what it is not

A discrete-event simulator for a Meshtastic mesh, with the SF++ archive protocols running on top as
real traffic. Three layers, and the separation matters when reading a result:

| Layer           | File                                | What it decides                                                                                                           |
| --------------- | ----------------------------------- | ------------------------------------------------------------------------------------------------------------------------- |
| **Physics**     | vendored `meshtasticator/lib/`      | who can hear whom, how long a packet holds the channel, whether a marginal link decodes                                   |
| **Transport**   | `sfpp/mesh.py`                      | the firmware's MAC and routing: CAD, TX queue, contention window, duplicate suppression, next-hop routing, hop accounting |
| **Application** | `sfpp/campaign.py`, `sfpp/chain.py` | the archive protocols - set reconciliation, and the chain walk it aims to replace                                         |

**Exactly three things are imported from the vendored tree**: `lib.phy` (path loss, airtime),
`lib.config` (presets, regions), `lib.radio_loss` (the SNR-to-PER curve). All physics. The vendored
tree's own discrete-event simulator - `discrete_event_sim.py`, `mac.py`, `node.py`, `packet.py` - is
**upstream's, models roughly 2.1-era behaviour, and is never called by anything here.** If you are
looking for firmware behaviour, it is in `sfpp/mesh.py` and nowhere else.

**It is not** regulatory evidence, a substitute for hardware, or a model of mobility. Terrain and
clutter are modelled only when `--scenario` asks for them (§5.10); without it the world is flat.
Duty cycle is enforced at the region's own limit by default, as the firmware does: airtime figures
are what the protocol _asks for_, and a send over the cap aborts. `node_air_util_tx_percent` reports
what each node would have to declare; `--duty-cycle-percent` overrides the limit and
`--no-duty-cycle` disables enforcement.
**§10 is the full list of what is simplified, assumed and absent, and every result from this tool is
bounded by it.**

### The two rules the transport is held to

Everything in `sfpp/mesh.py` obeys these. They are not style preferences - most of the real bugs
found in this simulator have been one of them broken somewhere, and each looked like a plausible
number until it was traced back.

**1. A node knows only what it can hear or perceive.** No node reads another's state, another's
position, or the shape of the mesh. What this looks like in practice:

- a relay byte is one byte, so two peers can share it and the receiver cannot tell which sent -
  `resolve_unique_last_byte` returns nothing rather than guessing;
- a traceroute is believed only where the immediate relay corroborates it, because the rest of the
  path is hearsay;
- an evicted peer is forgotten, and a stored route decays on its own clocks, because a node cannot
  know a route went stale;
- channel utilisation is the union of the stretches the radio sensed occupied, not the sum of the
  transmissions it could hear. **A receiver cannot count the transmitters it collided with**: it has
  one energy detector, and on failure it learns that an Rx failed, not why or how many were talking.
  That one was wrong until `18a7293`, and read as 184% of wall-clock before it was found.

**2. Only the observer has full knowledge, and only ever for measurement.** The run computes
quantities no device could: `truth`, the topological distance to every reachable node; the
reachability ceiling; the union across archives; the silent-loss audit. **None of them may reach a
decision a node makes** - they exist so a result can be compared against what was actually possible.
If an omniscient quantity starts feeding behaviour, the run stops measuring the protocol and starts
measuring the observer.

(Unrelated naming: `sfpp/oracle.cpp` and `check_oracle.py` are a differential test of the PinSketch
port against the firmware's C++, not the observer described here.)

### The one gap worth knowing before you read any result

**There is no client hydration path.** Archives accumulate messages and reconcile with each other, and
nothing models a client asking a server for what it missed. So `held` and `union` are what an archive
_has_, not what a user _gets_. The only measured end-user gain is bystander pickup - a node overhearing
a replayed object and filing it via the replay header.

---

## 2. Quick start

A flat run needs nothing installed: `python3 -m sfpp.campaign --length-defaults legacy --no-charts` is standard library only,
and so are the vendored modules it reaches for the link budget - `lib.phy`, `lib.config`,
`lib.radio_loss`, `lib.link_model`. The test suite is stdlib apart from one case: the Batumi envelope
check imports `lib.presets`, which needs `PyYAML` and pulls `simpy` in through `lib.node`. Without
them that one test errors and the other 507 pass.

Everything past a flat run does need packages, because `sfpp` now imports ten vendored modules
rather than the three it started with, and four of them are not stdlib:

| you want | you need | if it is missing |
| --- | --- | --- |
| a flat run, the test suite | nothing | - |
| `--scenario` (terrain, clutter, a real snapshot) | `PyYAML`, plus `numpy`, `pandas` and `simpy` transitively - `lib.presets`, `lib.map_input` and `lib.osm_clutter` each reach `lib.node` (simpy), `lib.common`/`lib.point` (numpy) and `lib.discrete_event` (pandas) | `ImportError`, at the point the scenario loads |
| charts, the mesh map, the digest page | `matplotlib` | the run writes its JSON and skips the picture |
| `sfpp.check_oracle` | a **C++ compiler** (`g++`) and a firmware checkout | see §9.2 |

**There are two requirements files, and the distinction is the whole point.**
`sfpp/requirements.txt` is this simulator's: PyYAML required, matplotlib and pytest optional.
`requirements.txt` at the repository root is the whole tree's - eight pinned dependencies for the
discrete-event and interactive simulators. Install the root one in a virtualenv for anything past a
flat run, because the scenario path reaches three of its packages transitively; the versions are
pinned, and a run outside those pins is not a run this tree has tested.

> This section said "nothing needs installing… two optional extras" until 2026-08-21, and the reason
> is drift between those two files rather than anything about the move. `sfpp/requirements.txt` is
> `sim/requirements.txt` renamed, and it had already been corrected - CI caught the PyYAML gap when a
> clean runner failed three tests on the preset path, and the file now records that. This section was
> never updated to match its own sibling, and separately went stale on "standard library only" when
> the vendored imports grew from three to ten.

```bash
python3 -m unittest discover -s sfpp -t . -p 'test_*.py'   # a gate, not a formality
python3 -m pytest sfpp -q                                  # the same suite, shorter output

# one scenario. JSON, statistics report and charts are all written by the run itself
python3 -m sfpp.campaign --length-defaults legacy --hours 24 --seed 1 --protocol sr --out /tmp/r/run.json

# a swept arm, three seeds; same three outputs per block
python3 -m sfpp.sweep --list
python3 -m sfpp.sweep --block PR-protocol --seeds 3 --seed-base 990001 --out /tmp/r

# long work that must survive the shell that started it
./run-blocks.sh /tmp/r 440001 MS-oversubscribed TH-congestion-input SF-sr-retries
./run-blocks.sh --status /tmp/r
```

A run leaves three things beside each other, and needs no post-processing step to be readable:

```
/tmp/r/run.json            the full report
/tmp/r/reports/run.txt     the per-portnum statistics, text marked and first
/tmp/r/figures/run.svg     the charts, footered with commit, seed and duration
```

---

## 3. Operating functions

| Module            | Run as                 | Purpose                                                                           |
| ----------------- | ---------------------- | --------------------------------------------------------------------------------- |
| `campaign.py`     | `-m sfpp.campaign`     | one scenario end to end; writes JSON, report and charts                          |
| `sweep.py`        | `-m sfpp.sweep`        | a named block: one arm, several values, shared seeds; same three outputs         |
| `design.py`       | `-m sfpp.design`       | the three-axis cross: archive configuration x rival x mesh, one job per cell     |
| `matrix.py`       | `-m sfpp.matrix`       | place and radio crossed over real ground, with controls                          |
| `collate.py`      | `-m sfpp.collate`      | many runs' JSON reduced to one digest, with the standing gates applied           |
| `report.py`       | `-m sfpp.report`       | per-portnum statistics as distributions, text marked and first                    |
| `analyse.py`      | `-m sfpp.analyse`      | markdown tables from saved JSON, re-tabulated without re-running                  |
| `autochart.py`    | (automatic)            | charts rendered by the run that produced the data                                 |
| `tuning.py`       | `-m sfpp.tuning`       | recommended values with evidence, confidence, and what would overturn each        |
| `figures.py`      | `-m sfpp.figures`      | the earlier rounds' block figures (reach, cadence, resolve, capacity, loss, place) |
| `figures3.py`     | `-m sfpp.figures3`     | the campaign's set-piece figures (mesh shapes, protocol comparison, coverage gap) |
| `experiment.py`   | `-m sfpp.experiment`   | one-off comparisons that are not worth a named block                             |
| `diagram.py`      | `-m sfpp.diagram`      | draws a *synthetic* mesh's link graph, for checking a topology rather than a result |
| `meshmap.py`      | (`--mesh-map`)         | draws the mesh a **run actually had**: positions, roles, archives, fragile links |
| `check_oracle.py` | `-m sfpp.check_oracle` | compiles `PinSketch.cpp` and diffs it against `pinsketch.py`                      |
| `knowledge.py`    | (library)              | per-node NodeDB state, partitions, stale beliefs                                  |
| `analytic/`       | `-m sfpp.analytic.*`   | pre-transport closed-form and Monte-Carlo models, kept as a cross-check           |
| `run-blocks.sh`   | `./run-blocks.sh`      | detached runner: `setsid`, a lock, a manifest, and a test gate                    |
| `nextup.py`       | `-m sfpp.nextup`       | which part of a sweep has gone longest without a digest - what the schedules run next |
| `bench.py`        | `-m sfpp.bench`        | T2/T6/T16/T17/T7 as simulator scenarios: three archives + one stock relay, short links, SHORT_FAST or MEDIUM_SLOW |
| `summarise_d1.py` | `-m sfpp.summarise_d1` | a results directory as one table: M13/M14, sync airtime, pickups, D19 gates and paired 95% intervals |
| `scorecard.py`    | `-m sfpp.scorecard`    | `stored DIR` reads results and traces already on disk and prints, per cell and with the spread over seeds, archive coverage against what any archive held, backlog, SF++ airtime by phase and the hottest nodes; `paired DIR` prints M1, M3 and M4 against the shared off and no-absence controls with a 95% t-interval and the worst seed; also defines the `scorecard` section every bench result carries (§7.9) |

**Two scripts in the tree are not part of any of this, and their numbers are not about this
transport.** Both drive the vendored `lib/discrete_event_sim.py` - upstream's own simulator, roughly
2.1-era, which §1 notes is never called from `sfpp/`. Neither is wired into CI, and a figure from
either describes a code path no scheduled sweep and no gate exercises:

| Script                     | What it is                                                                                                    |
| -------------------------- | ------------------------------------------------------------------------------------------------------------- |
| `utils/time-discrete-sim.py` | a `timeit` wall-clock benchmark of the **vendored** simulator. For a timing figure about this transport, read `wall_seconds` in any report, or `seconds_per_sim_hour` in a digest |
| `batchSim.py`              | upstream's repetitions-and-plots harness (3-30 nodes, Tk + matplotlib, interactive). Measures the same metric family `campaign.py` reports in far more depth, over the older physics |

**Both `campaign.py` and `sweep.py` write their own JSON, statistics report and charts.** That is
deliberate: an unattended or remote run has to leave a complete, readable result behind without
anyone remembering a second command, and its stdout is not always kept. `report.py` and `analyse.py`
remain for re-tabulating saved JSON without re-running it, not for making a run readable in the
first place.

The two `figures*.py` tools are the exception - they draw from blocks pinned by name, so they take
`--runs` and `--out` and say which file they wanted rather than skipping in silence. A block run
under `--grid` carries the grid in its filename, which is the usual reason one is not found.

`python3 -m sfpp.sweep --list` prints the named blocks. `python3 -m sfpp.design --list` prints the
cells of the cross. `python3 -m sfpp.matrix --list` prints the matrix cells and, since each carries a
sentence, what each one covers.

### 3.1 Version, and whether two runs are comparable

Every report, digest, figure footer and CI artifact carries **`sim_version`** beside the transport
commit, because they answer different questions: the commit says exactly which code produced a run, the
version says whether two runs measured the same thing. A commit does not order, does not survive a
rebase, and cannot tell you that a confound was fixed in between.

`sfpp/version.py` holds the number and its history, and the history is the changelog to check when a
stored result looks wrong. **MINOR is bumped whenever a change makes earlier results incomparable** - a
fixed confound, a changed default, a corrected measurement; PATCH for anything that cannot move a
number. `collate.py` warns when one round contains more than one version, because those blocks cannot be
read against each other.

Current: **1.1.0** - placement draws from its own RNG stream (TRAPS.md #12), and the matrix and cross run
72 simulated hours rather than 2 and 24. **Both invalidate earlier figures**: anything involving
`random-any` or `random-clients`, and every matrix or design number measured at the old durations.

### 3.2 The four sweep surfaces, and what each is for

Four things declare cells, they answer different questions, and a result from one does not substitute
for a result from another. Every cell of all four carries a one-sentence description, enforced by a
test - `sweep.DESCRIPTIONS` for the blocks, `design.describes()` and `matrix.describes()` composed
from their coordinates. A cell without one cannot be added.

| Surface | Cells | Scheduled | Asks |
| --- | --: | --- | --- |
| `sweep.py` blocks | 87 | nightly 02:10 UTC, one job per block | **What does one mechanism do?** One arm moves, the archive is on in every cell, against a synthetic mesh with a landform drawn for the night. Cannot say what the archive is worth, because it is never off |
| `matrix.py` cells | 6 | weekly Sun 03:40 UTC, one job per (cell, seed) | **Does a preset ordering survive scaling, and does any deliberate placement beat chance?** Three presets x two scales over real Batumi ground, crossed against placement and count, with a no-archive baseline per seed |
| `design.py` cells | 65 | weekly Sun 04:40 UTC, one job per (cell, seed) | **Is the archive worth it, against what else you could spend instead?** Five meshes x thirteen rivals, each crossed against the archive off and at every placement and count - so every number is a difference against the same mesh at the same seed |

**Each firing checks what the one before actually produced.** The matrix and the cross are cut into
daily parts - two cells and one mesh - and which part runs is decided by the archive, not the calendar:
`sfpp/nextup.py` picks whatever has gone longest without a digest, never-run first. A date-keyed
rotation marches on regardless, so a day that failed or never fired left its part missing until the
cycle came round again, with nothing to notice it. This way a failed part still has no digest, so the
next firing picks it again; once it lands, coverage advances. Stateless - there is no cursor to get out
of step, only the record of what has run. The workflows' `cells` and `mesh` dispatch inputs still
override it by hand; they are workflow inputs rather than command-line flags, which is why they
carry no dashes.

Two consequences: an in-flight run has no digest yet, so two firings close together could choose the
same part - the workflows' concurrency groups serialise them, and by the time the second plans, the
first's digest exists. And a part that keeps failing keeps being chosen, which is intended: it is the
part with no results, and it shows up as a run failing repeatedly rather than as a silent gap.

**Durations differ and are not an oversight.** The blocks sweep runs 36 simulated hours, the matrix and
the cross 72. Seventy-two is `campaign.py`'s own default and the minimum that shows a diurnal effect as
an effect: `--diurnal commuter` is a 17:1 peak-to-trough curve, so a 24 h run samples it exactly once
and cannot tell a time-of-day result from wherever `--start-hour` landed. The slower build-ups need it
too - the hop-scaling loop needs time to converge at all (§10.4), and `held` measured while the first
buckets are still filling is not the same number as the same mesh once reconciliation has run a few
bucket-close cycles.

**`sweep.py` and `design.py` answer different questions and neither substitutes for the other.** A
block sweep moves one flag at a time with the archive switched on in every cell - `--protocol` is not
in its BASE and the campaign default is `sr` - so it says what a variable does to a mesh and can
never say what the archive is worth, because the archive is never off. The cross puts the archive on
one axis, everything that could be deployed instead of it on a second, and the mesh on a third, so
every number is a difference against the same mesh at the same seed with the archive off. Read a
block sweep for mechanism and the cross for deployment advice.

---

## 4. Every parameter

### 4.1 Mesh shape and size

| Flag                     | Default          | Meaning                                                                                                               |
| ------------------------ | ---------------- | --------------------------------------------------------------------------------------------------------------------- |
| `--nodes`                | 60               | node count                                                                                                            |
| `--area`                 | 8000             | side of the placement square, metres                                                                                  |
| `--min-dist`             | 300              | minimum spacing when placing nodes; lower it for a bench's short links                                                |
| `--scale-area`           | off              | grow the area as √(n/60) so **density is held constant**. Without it, a size sweep measures density and calls it size |
| `--topology`             | see §5           | omitted: the committed synthetic reference world. `uniform` is the generated control; §5 has every shape              |
| `--stretch`              | 1.0              | scale every distance by this factor, about the centroid, **after** placement. Unlike `--area` it keeps the same nodes in the same arrangement, so an arm is paired with its own control. Read `report["stretch"]` and see §5.7 |
| `--router-fraction`      | 0.1              | share promoted to ROUTER, chosen by degree                                                                            |
| `--router-late-fraction` | 0.0              | share as ROUTER_LATE                                                                                                  |
| `--client-base-fraction` | 0.0              | share as CLIENT_BASE                                                                                                  |
| `--role-mix`             | empty            | named role census, e.g. `westcoast-mesh-2026-08`. Empty keeps `--router-fraction` and the other shares                       |
| `--platform-mix`         | `uniform`        | board mix; decides each node's hot-store size. Inert unless `--max-num-nodes` is left unset          |
| `--siting-mix`           | `uniform`        | where nodes physically are, as a per-node gain offset. **Assumed, not measured** - see §10          |
| `--role-placement`       | `degree`         | where the router-like roles go: `degree` on the best-connected nodes as an operator would, `inverse` on the worst, `random` to separate the role from its usual siting |
| `--amplifier-mix`        | `none`           | power amplifiers as **separate transmit and receive gain**: `modest` +8/0 dB, `high` +15/0, `lossy` +15/−3. Mixes: `sprinkled`, `arms-race`. **Assumed, not measured** |
| `--amplify-worst`        | 0.0              | fit a high amplifier to this share of the worst-connected nodes, after the links exist. The field pathology: the node nobody can hear gets a PA and is then heard by everyone while still hearing almost nobody |
| `--admin-probes-per-hour` | 0.0             | attempt this many admin sessions per hour, spread over 1..N hops of separation. A session is a PKI DM out and a reply back, and **both legs must land** |
| `--admin-max-hops`       | 5                | the largest separation admin sessions are attempted at |
| `--admin-attempts`       | 3                | how many times an operator presses a change before giving up. **Not a firmware constant** - the firmware has no retry loop here - so it is an assumption about the person. Each attempt gets the firmware's own 300 s outstanding-request window (`AdminModule.h:109`) |
| `--favourite-routers`    | off              | router-like nodes favourite each other, so relays between them keep their hop limit                                   |

### 4.2 Hop limits

| Flag                               | Default      | Meaning                                                                                                                                                 |
| ---------------------------------- | ------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `--hop-limit`                      | 3            | one limit for every node                                                                                                                                |
| `--hop-spread` / `--no-hop-spread` | **on**       | per-node limits 3-7                                                                                                                                     |
| `--hop-assign`                     | `observed`   | `observed` is the measured per-role configured hop base; `centrality` is the operator-style edge-node spread (confounded with position); `random` isolates the limit's own effect |
| `--hop-target-nodes`               | 40           | how many nodes the hop recommendation aims to reach - `HopScalingModule`'s `TARGET_AFFECTED_NODES`. Scales the **hop limit**; `--congestion-pivot` is the other, unrelated scaling and stretches the **interval**. The one-hop ceiling follows this, keeping the firmware's 40:80 ratio |

### 4.3 Radio and firmware behaviour

| Flag                        | Default      | Meaning                                                                                          |
| --------------------------- | ------------ | -------------------------------------------------------------------------------------------------- |
| `--region`                  | `US`         | regulatory region; sets the frequency plan, power ceiling and default duty cycle. See §5.5 |
| `--preset`                  | `LONG_FAST`  | modem preset, **one per mesh**. **Changes reception, not just airtime** - see §6 and §5.4. Seven the firmware ships were missing from the vendored table and are now present; two more are ours and not upstream |
| `--tx-power`                | region limit | transmit power in dBm. The region limit is a ceiling an operator may use, not one they must    |
| `--path-loss-model`         | `3gpp-suburban` | which of the seven path-loss models to use, by name. This was pinned to `3gpp-suburban` with no way to change it and no record in the report: at 1.5 m antennas its exponent is 4.49 and the raw budget gives no link past about a kilometre, which is why a fitted scenario calibration replaces it rather than correcting it. `docs/radio_model.md` has the table |
| `--profile`                 | `2.8`        | which release series' rules to obey: `2.4` … `2.8`, or `legacy`. See §9.1                        |
| `--old-profile`             | `legacy`     | the rules the `--legacy-fraction` share runs instead. Inert at `--legacy-fraction 0`             |
| `--legacy-fraction`         | 0.0          | share of nodes on `--old-profile`, drawn at random not by degree                                 |
| `--profile-flag NAME=VALUE` | -            | override one rule, repeatable. A specific pathology lives here rather than as a fake version     |
| `--rebroadcast-mode`        | per role     | mesh-wide override: `ALL`, `ALL_SKIP_DECODING`, `LOCAL_ONLY`, `KNOWN_ONLY`, `CORE_PORTNUMS_ONLY`, `NONE`. Unset, a ROUTER is on `CORE_PORTNUMS_ONLY` (`NodeDB.cpp:1864`), CLIENT_HIDDEN on `LOCAL_ONLY`, and every other role on `ALL` |
| `--client-base-mode`        | `develop`    | `current` is the release-profile CLIENT_BASE model; `develop` is the merged favourite-heard rule; `pr12545` is the favourites-free direct/indirect late fill-in |
| `--rebroadcast-timing`      | `current`    | `pr12544` reverses the SNR rings so the farthest (lowest-SNR) receivers draw from the larger window |
| `--opaque-hop-cost`         | `current`    | `pr12459` keeps an opaque relay's hop limit when the relay is a zero-cost favourite router |
| `--zero-hop-relay`          | `current`    | `pr12289` lets a zero-cost eligible packet relay once more when it arrives at hop limit 0 |
| `--max-num-nodes`           | 120          | modelled `MAX_NUM_NODES`. Sizes the hot store **and** bounds the congestion input                |
| `--warm-num-nodes`          | from board   | `WARM_NODE_COUNT`: identities kept for peers evicted from hot, so a DM still encrypts. 0 disables |
| `--signature-policy`        | `COMPATIBLE` | `config.security.packet_signature_policy`, sending and receiving: `COMPATIBLE` (never signs), `BALANCED`, `STRICT` |
| `--archive-signature-policy`| -            | signing policy for the designated archives only; unset follows `--signature-policy`, and `--signed` is the shorthand for BALANCED archives |
| `--signing-policy-map`      | empty        | per-node signing policy overrides, e.g. `3:STRICT,7:BALANCED`; unset keeps the mesh default                            |
| `--discard-unattested`      | off          | under a Strict archive, discard an unattested recovered object's content (`verified_hole`) instead of holding it (`held_undispensable`) |
| `--tm-rate-window-s`        | 0            | TrafficManagementModule's per-sender rate window in seconds; 0 is off                           |
| `--tm-rate-max-packets`     | 0            | packets per sender per window before the rest are consumed and not relayed; 0 is off            |
| `--duty-cycle-percent`      | region limit | override the region's duty cycle for every node                                                 |
| `--no-duty-cycle`           | off          | do not enforce the duty cycle; `node_air_util_tx_percent` is still reported                    |
| `--traceroute-per-hour`     | 0.0          | route discoveries per node per hour - what seeding next-hop routing costs                        |
| `--trace-interval-s`        | 0            | sample every adaptive quantity per node this often and keep the series; 0 disables               |
| `--no-adopt-hop-recommendation` | off      | compute the hop recommendation but do not apply it, as the control                               |
| `--dm-transport`            | `hop-by-hop` | `flood` sends it as the firmware does - addressed, no `want_ack`, so it floods within its hop limit and teaches no route; `transport` routes it as a DM through next-hop routing and its retry ladder |
| `--dm-mode`                 | `directed-with-late-flood` | how a DM escalates. Inert unless `--dm-transport transport`                         |
| `--coding-rate-ladder`      | off          | raise the coding rate on each retransmission. Not in any release                                 |
| `--coding-rate-var`         | off          | choose the coding rate per link, one step toward 4/5 where the sender has margin to spend and one toward 4/8 where it has not, from the RSSI it has itself heard. **Not in any release.** Which way there is room is a property of the preset (`MeshRadio.h`): 4/5 on the short, medium, lite and tiny-fast presets, **4/6 on `NARROW_FAST`, `NARROW_SLOW` and `TINY_SLOW`**, 4/8 on `LONG_TURBO`, `LONG_MODERATE` and `LONG_SLOW` - so only those three 4/6 presets can move both ways. A step landing on the preset's own rate is recorded as no decision |
| `--coding-rate-var-margin-db` | 10.0       | the margin over sensitivity above which `--coding-rate-var` calls a link comfortable - that proposal's arm |
| `--tx-power-var`            | off          | choose transmit power per **addressed** packet, coming down to leave the headroom over sensitivity on the link it will use, never up. **Not in any release** |
| `--tx-power-var-headroom-db` | 6.0         | what `--tx-power-var` leaves on the link after coming down - that proposal's arm |
| `--tx-power-var-broadcast`  | off          | let `--tx-power-var` reduce broadcasts too, sized to the weakest neighbour the sender has *heard*. Off because that is not the weakest neighbour it **has**: measured at 24 nodes over an hour it takes text reach from 0.532 to 0.079, every reduction at the 15 dB cap, since the peers a node has not heard are the ones it stops reaching. Kept as the honest measurement of the aggressive reading |
| `--extra-repeats`           | off          | tolerate a second heard copy before cancelling our own rebroadcast. Not in any release           |
| `--congestion-mode`         | `adaptive`   | recompute the broadcast throttle per node from its own online count, or one mesh-wide value      |
| `--congestion-pivot`        | 40           | node count below which nothing throttles at all - `Default.h`'s literal in `congestionScalingCoefficient`. Raising it lets a larger mesh keep its intervals. Scales the **interval**, not the reach |
| `--no-phy-loss`             | off          | disable the empirical SNR-to-PER curve                                                           |
| `--no-link-shadowing`       | off          | decide the link graph by distance alone - no per-pair shadowing, no radio skew. **A control, not a deployment**: it is what makes a manufactured shape such as `--topology line` survive into the mesh the run actually has, since 6 dB of shadowing is half an octave of distance. Read `models.asymmetric_links` |

**On `--profile`.** Each value is a **release series taken at its final release**, dated by walking
the firmware's own tags. `2.8` is this tree, read line by line; `2.4` through `2.7` turn off the
behaviours that arrived after that series. `legacy` is **not a firmware version** - it is this
simulator's own pre-fold-in transport, kept so a result can be attributed to a rule change rather
than to the rewrite around it. §9.1 has the full register and §10.2 what each profile is confident
about.

Useful individual flags: `clamp_cw=true` restores the unclamped Arduino `map()` contention window,
`router_cw_floor=true` the old router-pinned window, `max_backoffs=400` the defect that discarded two
thirds of rebroadcast attempts.

### 4.3a Setup switches and `--conf`

Every switch below is applied to the run's `Config` after `make_config`, on one code path shared with
`--conf NAME=VALUE`. A named switch and `--conf` that name the same attribute are both accepted;
`--conf` comes last and wins. The applied set is recorded under `report["setup"]["overrides"]` and
hashed into `report["setup"]["fingerprint"]`, so two same-seed runs that differ only by a switch are
never interchangeable. `docs/sim-user-guide.md` is the operating guide; `docs/configuration.md` has
the model detail.

| Flag | Default | Meaning |
| ---- | ------- | ------- |
| `--conf NAME=VALUE` | empty | set any `Config` attribute, repeatable. The value is coerced to the attribute's own bool/int/float/str type; dicts, lists and methods are refused. `none` resets an unset attribute |
| `--configured-tx-power` | region limit | the `Config`'s own `PTX` after `make_config`; `--tx-power` is the usual way to reach the same ceiling |
| `--channel-num` | unset  | frequency slot, 1-based as the firmware's `channel_num`; 0 takes the region default |
| `--antenna-gain-dbi` | unset  | antenna gain of every node |
| `--antenna-height-m` | unset  | antenna height of every node |

**Collisions and the PHY loss curve.**

| Flag | Default | Meaning |
| ---- | ------- | ------- |
| `--capture-collision` / `--no-capture-collision` | off | same-SF capture: a stronger overlapping frame survives, a weaker one is lost |
| `--capture-threshold-db` | unset  | how many dB stronger a frame must be to capture the receiver |
| `--payload-overlap-loss` | unset  | share of a payload-scoped collision still lost when capture applies |
| `--phy-loss` / `--no-phy-loss` | on | the empirical SNR-to-PER payload-loss curve. `--no-phy-loss` is the control |
| `--phy-loss-model` | unset  | the payload-loss curve's own name |
| `--phy-loss-transition-db` | unset  | width of the curve's transition around its half-way point |
| `--phy-loss-reference-bytes` | unset  | packet size the half-way point is quoted at |
| `--phy-loss-long-packet-db-per-100b` | unset  | extra loss per 100 bytes over the reference |
| `--phy-loss-min-success` | unset  | floor on the curve's success probability |
| `--phy-loss-max-success` | unset  | ceiling on the curve's success probability |

**Noise and interference.** `--noise-model thermal` derives the floor from kTB for the preset's
bandwidth; `fixed` reproduces the vendored constant. `--noise-floor-sigma-db` and
`--noise-floor-tau-ms` are the *per-node static* floor, distinct from the moving field's
`--noise-profile`, `--noise-sigma-db` and `--noise-tau-ms`.

| Flag | Default | Meaning |
| ---- | ------- | ------- |
| `--noise-floor-dbm` | derived | median noise floor in dBm; unset derives it from kTB for the preset's bandwidth |
| `--noise-floor-sigma-db` | unset  | spread of the per-node static noise floor, in dB |
| `--noise-floor-tau-ms` | unset  | coherence time of the static floor, in ms |
| `--interference-level` | unset  | long-run share of time a foreign transmitter holds a node's channel, in [0, 1] |
| `--interference-busy-ms` | derived | mean length of one foreign busy stretch in ms; unset derives it from a full frame |

**Links, shadowing and path loss.**

| Flag | Default | Meaning |
| ---- | ------- | ------- |
| `--link-shadowing` / `--no-link-shadowing` | on | per-pair shadowing and per-node radio skew; the negative is distance alone |
| `--shadowing-mean-db` | unset  | mean of the per-link log-normal shadowing |
| `--shadowing-stddev-db` | unset  | standard deviation of the per-link shadowing |
| `--radio-asymmetry-db` | unset  | per-node per-direction radio offset |
| `--path-loss-gamma` | unset  | path-loss exponent of the `GAMMA`/`D0`/`LPLD0` model |
| `--path-loss-d0-m` | unset  | reference distance of that model, in m |
| `--path-loss-lpld0-db` | unset  | reference path loss at `D0` |
| `--path-loss-distance-floor-m` | unset  | shortest distance any path-loss model uses |
| `--fspl-excess-n` | unset  | exponent of the `fspl-excess` model |
| `--fspl-excess-db` | unset  | fitted level of the `fspl-excess` model |
| `--fspl-excess-sigma-db` | unset  | shadowing drawn by the `fspl-excess` model |
| `--reported-snr-min-db` | unset | lower clamp on a reported SNR |
| `--reported-snr-max-db` | unset | upper clamp on a reported SNR |

**Timing, CAD and the utilisation gate.**

| Flag | Default | Meaning |
| ---- | ------- | ------- |
| `--preamble-symbols` | unset  | LoRa preamble symbols |
| `--connectivity-map` / `--no-connectivity-map` | on | the reachability optimisation |
| `--connectivity-map-margin-db` | unset  | RSSI margin the map keeps over sensitivity |
| `--channel-util-tx-limit-percent` | unset  | utilisation above which periodic traffic is not originated |
| `--channel-util-polite-limit-percent` | unset  | the polite share of that gate |
| `--channel-util-gate` / `--no-channel-util-gate` | on | the firmware's channel-utilisation transmit gate |
| `--channel-util-retry-ms` | unset  | how long a gated module waits before trying again |
| `--channel-util-gate-polite` / `--no-channel-util-gate-polite` | on | use the polite limit rather than the hard one |
| `--channel-utilization-periods` | unset  | ten-second buckets in the audible-air window |
| `--utilization-tx-periods` | unset  | one-minute buckets in the own-transmission window |
| `--packet-history-max` | unset  | `PacketHistory` capacity, the duplicate-suppression ring |

**World: terrain and clutter.** The scenario or topology file decides whether these run; the
switches tune the models when it does.

| Flag | Default | Meaning |
| ---- | ------- | ------- |
| `--terrain-max-loss-db` | unset  | largest excess loss terrain may add |
| `--terrain-profile-samples` | unset  | samples along a terrain profile |
| `--terrain-fresnel-clearance` | unset  | Fresnel radius fraction required for a clear link |
| `--clutter-urban-loss-db-per-km` | unset  | urban land-cover excess loss per km |
| `--clutter-suburban-loss-db-per-km` | unset  | suburban land-cover excess loss per km |
| `--clutter-forest-loss-db-per-km` | unset  | forest land-cover excess loss per km |
| `--clutter-open-loss-db-per-km` | unset  | open land-cover excess loss per km |
| `--clutter-max-loss-db` | unset  | largest excess loss land cover may add |

**SF++ protocol and the coded/power proposals.** `--dcr` and `--dtp` turn on behaviour no release
ships; the report lists them under `proposals`.

| Flag | Default | Meaning |
| ---- | ------- | ------- |
| `--dcr` / `--no-dcr` | off | Dynamic Coding Rate: choose the CR per packet from local pressure |
| `--dcr-min-cr` | unset  | lowest CR the policy may use |
| `--dcr-max-cr` | unset  | highest CR the policy may use |
| `--dcr-user-min-cr` | unset  | operator's own CR floor |
| `--dcr-cr8-airtime-limit-percent` | unset  | CR8 airtime share above which DCR backs off |
| `--dcr-idle-util-percent` | unset  | utilisation at or below which the channel counts idle |
| `--dcr-busy-util-percent` | unset  | utilisation at or above which the channel counts busy |
| `--dcr-congested-util-percent` | unset  | utilisation at or above which it counts congested |
| `--dcr-busy-queue-depth` | unset  | queue depth at which the node counts busy |
| `--dcr-congested-queue-depth` | unset  | queue depth at which the node counts congested |
| `--dtp` / `--no-dtp` | off | Dynamic TX Power: lower power per addressed packet, never above the ceiling |
| `--dtp-max-power-drop-db` | unset  | largest drop DTP may apply |
| `--dtp-power-step-db` | unset  | one DTP power step |
| `--dtp-min-tx-power-dbm` | unset | lowest power DTP may choose |
| `--dtp-strong-link-margin-db` | unset  | margin over sensitivity at which a link counts strong |
| `--dtp-very-strong-link-margin-db` | unset  | margin over sensitivity at which a link counts very strong |

The channel-utilisation gate family and `PACKET_HISTORY_MAX` are read by `sfpp.mesh` only when the
run names them; their historical defaults stay in place otherwise. DCR and DTP are read by the mesh
TX path when enabled. `--channel-util-retry-ms` has no periodic-module retry path on `sfpp.mesh`;
naming it fails loudly rather than pretending to space a retry. Interference and the connectivity
map are **not modelled** on the `sfpp.mesh` path: naming either fails loudly rather than silently
doing nothing.
### 4.4 Offered load

| Flag                                          | Default       | Meaning                                                                                                                                      |
| --------------------------------------------- | ------------- | -------------------------------------------------------------------------------------------------------------------------------------------- |
| `--broadcast-interval-s`                      | per-class mix | one interval for every device class. **This is the denominator every airtime share is quoted against**                                       |
| `--text-per-hour`                            | unset         | texts per eligible node per hour; unset keeps the measured profile's per-role rate. An explicit value is the scenario flag (0.16 is the NYC rate). The default campaign's load axis moves this with the device intervals |
| `--position-interval-s`                      | unset         | a device's position broadcast interval; unset keeps 900 s (4 per hour)                                                           |
| `--telemetry-interval-s`                     | unset         | a device's telemetry broadcast interval; unset keeps 1800 s (2 per hour)                                                          |
| `--nodeinfo-interval-s`                      | unset         | a device's NodeInfo interval; unset keeps 10800 s (3 hours), the firmware default                                                |
| `--diurnal`                                   | `commuter`    | `flat`, `sinusoid`, `commuter` (17:1 peak-to-trough). Applies to text, position and DMs - human traffic - not to telemetry or nodeinfo, which a device reports on a timer regardless of the hour. **Nearly inert on a run shorter than a day**: a 2 h run samples two hours of a 24 h curve |
| `--dm-per-hour`                               | 0.0           | direct messages per originating node per hour. Both ends drawn from CLIENT and CLIENT_MUTE only - a router is infrastructure, and the addressed traffic it sees in the field is an admin session. PKI, `want_ack`, so they exercise next-hop routing and the retry ladder rather than the flood |
| `--dm-originator-fraction`                    | 1.0           | share of nodes anyone ever types on. Below 1.0 sprinkles unattended nodes - a solar repeater, a sensor, an owner who reads and never writes - which still relay and are still valid destinations, but never start a conversation |
| `--client-requests-per-hour`                  | 0.0           | ordinary clients that ask an archive for missed texts (R1); 0 disables the path                                     |
| `--manual-catchup-0hop`                       | off           | N direct clients, kept off the air, each ask an archive with hop limit 0; neighbours overhear and file the reply item frames (plan 6.5) |
| `--manual-catchup-control`                    | off           | take the same clients off the air and return them without sending the request: the paired control for the on arm |
| `--manual-catchup-clients`                    | 2             | how many direct clients send the 0-hop request                                                                         |
| `--manual-catchup-at-s`                       | 3600          | simulated second at which those clients return and send the request                                                     |
| `--client-fraction`                            | 0.1           | share of non-archive nodes that are clients when requests are enabled                                                |
| `--client-outage-hours`                        | 0.0           | mean length of a client outage, drawn 0..2x. **An assumption**, not a measured distribution; calibrate from D7 |
| `--client-outages`                             | 1             | outages per selected client, spaced through the run (P3/S6 presence)                                                     |
| `--client-page-cap`                            | 50            | archive-side page cap for a client request; the app's ask is clamped to it                                               |
| `--client-lane`                                | none          | client replies' share of the 30-frame serve window (10 or 20); none is today's shared budget                            |
| `--range-arm`                                  | off           | Q2e on-demand stamped-time range sketch: off, A (broadcast reply) or B (archive decodes)                               |
| `--fallback`                                   | listing       | whole-window mismatch fallback: `listing` (today), `range-split` (analysis §2.6), `staged` (§2.5), `extension` (§2.4) or `interval` (§2.3) |
| `--fallback-capacity`                          | 0             | force the fallback sketch capacity instead of the advert's; 0 keeps the advert's                                       |
| `--request-advert`                             | off           | replace the listing pull with the requester's interval sketch: the archive decodes the gap and serves it directly, falling back to the listing (plan step 4.5) |
| `--reply-seq`                                  | off           | carry `request_id` and `reply_seq` (`x` of `y`) on item frames, so a lost reply is re-asked before the progress deadline (plan step 4.5) |
| `--range-capacity`                             | 32            | Q2e capacity: fixed 32, or adaptive from the reply count                                                               |
| `--passive-bystander`                          | 0             | Q2e: last N down/returning targets send no range, enum or item request; they still advertise and answer                |
| `--advert-arm`                                 | B             | Q2f: B content-bucket adverts, W one whole-window sketch advert over W                                                 |
| `--window-exchange`                            | per-node      | whole-window exchange state: `per-node` follows the firmware (one exchange per archive, ended 15 min after its last send; the next mismatching advert starts a new pull); `per-node-suppress` is sim 1.53.0, which also refused a failed summary until it changed; `global` is the model before sim 1.53.0. Both kept to reproduce old results |
| `--advert-window-capacity`                     | unset         | Q2f/Q2g: W sketch capacity; unset is 48, `adaptive` is clamp(ceil(1.5 x writes since the previous advert), 4, 48), `per-peer` is clamp(ceil(1.5 x last decoded difference), 4, 48) |
| `--item-dedupe`                                | off           | Q2h: one in-flight item request per hash across peers; splits/fallbacks skip requested or held items                     |
| `--util-gate`                                  | off           | the firmware's SF++ utilisation gate: adverts and exchange starts need channel utilisation under 25%, every send under 40%, and both the last hour's TX under half the region duty cycle. A refusal is decided at the send, retried one drain interval later, does not spend the serve budget and does not count as a failed pull (M19) |
| `--shrink-on-loss`                             | off           | Q2i Wsf: step the advert cap and item-frame body through (48,168)->(32,128)->(16,96)->(8,64) on recent loss          |
| `--frame-body-max`                             | 168           | fixed item-frame body cap, one of 168, 128, 96 or 64 bytes; `--mvp` uses the corrected signed cap of 166 B         |
| `--frame-body-max-node`                        | empty         | per-node item-frame body cap as `INDEX:BYTES` (48..166); each archive splits to its own, as PortduinoGlue's per-process knob does |
| `--frame-ids-per-listing`                      | empty         | short IDs per ENUM_PROVIDE listing frame (40, 20 or 10); empty keeps the firmware's 40                           |
| `--frame-ids-per-request`                      | empty         | short IDs per ITEM_REQUEST frame (40, 20 or 10); empty keeps one unsplit request                                  |
| `--length-loss-model`                          | `sim`         | `sim` keeps the shipped length penalty, `none` removes it, `steep` adds a crystal-drift loss in airtime           |
| `--steep-loss-tau-s`                           | 2.0           | steep: survival `exp(-(airtime/tau)^gamma)`, tau in seconds                                                        |
| `--steep-loss-exponent`                        | 1.0           | steep: exponent `gamma` on the airtime ratio                                                                       |
| `--text-lengths-csv`                           | empty         | draw injected text lengths from this CSV's `payload_len` column, deterministically per seed                      |
| `--elapsed-windows`                            | off           | price W dd item frames with the firmware age field (2-byte tag plus varint) instead of the sim stamp                  |
| `--wage`                                       | off           | each archive declares R/W/N and reconciles only over a window both sides can cover                                     |
| `--wage-tomb`                                  | off           | keep evicted hashes for `--tomb-margin-s` so an age edge causes no chase or resurrection                               |
| `--wage-standard-tiers`                        | empty         | map each retention to the largest listed window tier at or below it, e.g. `24,48`                                      |
| `--wage-window-hours`                          | `from-retention` | declared window: `from-retention` or a fixed number of hours                                                       |
| `--tomb-margin-s`                              | empty         | how long an evicted hash stays a tombstone; empty follows `--window-margin-s`                                          |
| `--stamp-noise-s`                              | 0             | fixed per-object, per-archive age error, drawn in +/- this many seconds                                                |
| `--row-age-uncertainty-s`                      | 0             | under `--mvp`: largest extra per-row clock margin; drawn from the object hash, so both archives compute the same set     |
| `--no-time-reference-fraction`                 | 0             | under `--mvp`: share of rows no clock can date; excluded from every window and evicted before a dated row              |
| `--joiner-after-h`                             | off           | the last archive joins this many hours in, with `--joiner-old-h`, `--joiner-past-w-h`, `--joiner-objects`, `--joiner-window-h` |
| `--joiner-retention-h`                         | -             | the joiner's retention, when it differs from its window (default: its window) |
| `--passive-share`                              | 0             | Q2c: archives that never send range/enum/item requests: 0, 50 (half) or most (all but one)                             |
| `--holdoff-adverts`                            | 0             | Q2c hybrid: passive archives become active after this many advert intervals (0, 1 or 4)                                |
| `--client-request-selection`                   | `nearest`     | `nearest` (addressed), `broadcast` (no claim), or `claim` (deterministic backoff, one archive answers) |
| `--liar-archives`                              | 0             | make this many archives lie about `heard_ago_s` by `--liar-offset-s` (D3/M9)                       |
| `--liar-offset-s`                              | 3600          | how far a lying archive moves its time claim                                                         |
| `--archive-dms`                               | off           | put DMs in the archive as well as on the air. Off by default because SF++ archives broadcast text on the primary channel, so a DM is contention the archive cannot help with; turning it on measures a protocol change rather than the shipped one |
| `--archive-class`                             | -             | archive one or more extra content classes beside text (`position`, `telemetry`, `nodeinfo`); repeatable, each gets its own class set |
| `--advertise-class`                           | off           | send routine adverts for the archived extra class as well as text; default is request-only |
| `--start-hour`                                | 8.0           | so a run does not always begin in the quietest part of the day                                                                               |
| `--congestion-input`                          | `hotstore`    | what drives the throttle: `hotstore` (what the firmware does, and saturates), `truesize` (the unbounded ideal), `utilisation`                |
| `--no-congestion-scaling`                     | **on**        | the measured profiles are already post-scaling, so the coefficient is off by default; `--congestion-scaling` is the non-neutral arm that applies it again |
| `--congestion-scaling`                        | off           | apply the firmware's node-count interval scaling; for a configured interval or a synthetic load, not the measured profile |
| `--position-throttle`, `--telemetry-throttle` | 1             | region-profile integer multipliers                                                                                                           |
| `--catch-up-hours`                            | -             | defer reconciliation to the quiet hours, e.g. `02-06`. Empty reconciles any time                                                            |

### 4.5 Degradation

| Flag           | Default | Meaning                                                                                                               |
| -------------- | ------- | --------------------------------------------------------------------------------------------------------------------- |
| `--extra-loss` | 0.0     | flat loss floor on every reception                                                                                    |
| `--snr-jitter` | off     | one Gaussian SNR offset per packet per directed link, drawn from a seeded link stream; never from the shared RNG      |
| `--snr-jitter-default-sd` | 1.5 | jitter sd for a link with no observed spread; a link with a measured `snr_sd` uses it, otherwise at least three observations use (max - min) / 4 |
| `--burst-loss` | 0.0     | chance a node is deaf for a whole window                                                                              |
| `--burst-ms`   | 60000   | length of that window. A 60 s outage is nothing to a bucket that takes an hour to fill; 1800000 is the one that bites |

**Model correction flags** (corrected defaults; `legacy` selects the old behaviour):

| Flag | Default | Meaning |
| ---- | ------- | ------- |
| `--busy-union` | `exact` | merges overlapping channel-busy frames with bounded history and per-bucket credit; `legacy` keeps the latest-end rule |
| `--capture-lock` | `consistent` | resolves receiver lock across all audible overlapping frames; `legacy` compares only with the earliest interferer |
| `--position-dedup-order` | `firmware` | runs ordinary duplicate/role handling before the position dedup filter, so a ROUTER/ROUTER_LATE keeps a queued relay of the same ID; `legacy` keeps the position filter first |
| `--interval-units` | `firmware` | makes the position/telemetry interval helpers return `3600/rate` seconds and checks an explicit `--broadcast-interval-s` before role defaults; `legacy` keeps the old helper |
| `--prune-overlap` | `firmware` | retains transmissions whose end time is after the earliest outstanding start (or the airtime cutoff when none is outstanding); `legacy` keeps the old start-time filter |
| `--retry-defer-queued` | `firmware` | defers a retransmission timer when the original packet is still in the TX queue, without consuming an attempt or enqueuing a duplicate; `legacy` keeps the old retry |
| `--dupe-reack` | `firmware` | re-sends the ACK for a repeated addressed `want_ack` message when no ACK for that message is still in the TX queue; `legacy` keeps the old silence |
| `--payload-free-texts` | `count` | counts payload-free replay text packet receipts; `ignore` excludes them from received-text metrics and labels the ignored counts; `legacy` keeps the old `None` reception |
| `--availability-key` | `fixed` | `seed` salts the per-link presence draw with the run seed (`seed|tx|rx|id`), keeping same-seed reproducibility while changing draws across seeds; `fixed` keeps the legacy seed-free key (still off by default) |

Every resolved value of these flags is recorded in the run document's `opts` metadata.

**The ground under the mesh** (§5.10). Terrain, land cover, and real node geometry. Without
`--scenario` the world is flat and every figure below is inert, which is what every run before this
assumed without saying so.

| Flag                      | Default | Meaning                                                                                            |
| ------------------------- | ------- | -------------------------------------------------------------------------------------------------- |
| `--scenario`              | -       | `flat`, `rolling`, `ridge`, `valleys`, `coastal`, `alpine` put ground under a **generated** mesh; `batumi` is a **real** mesh over real ground and decides its own node count and roles; `map` cuts `--bbox` out of the public map |
| `--topology-file`         | -       | an anonymised topology JSON from `sfpp.topology_real` or `sfpp.pairfit3` (§5.12): node indices, local metres, roles, archive flags and a directed SNR for every link. Its geometry decides the node count and its archive flags decide the archives; an unlisted pair is no link |
| `--topology-inclusion`    | central | keep only the largest strongly connected component of the built live link graph. `central` (default) filters the scenario before the mesh is built and still refuses an archive outside the body; `all` keeps every node for reproducing an old result. Synthetic and landform worlds have no fixed link table and are left unfiltered |
| `--bbox`                  | -       | `min_lat,min_lon,max_lat,max_lon`. Required by `--scenario map`                                     |
| `--scenario-limit`        | -       | keep at most this many nodes from a `map` fetch                                                     |
| `--mirror`                | 1       | tile a real scenario into this many mirrored copies, ground and all. Reflected, not repeated: a translated copy lands on terrain the grid never surveyed and gets a featureless plateau. Seam-spanning pairs are outside a fitted scenario's training range |
| `--unlock-scenario`       | -       | release a real snapshot's recorded attributes to the command line: `roles` (roles and mute flags), `hop-limits` (the per-node limits), `all` for both. Repeatable. Without it those flags are inert on `batumi` - see §5.10. Recorded in `report["ground"]["unlocked"]`, because an unlocked run is a counterfactual on that geometry rather than the mesh the snapshot describes |
| `--no-terrain`            | off     | keep the scenario's geometry and flatten its ground. **The paired run that prices terrain on its own** |
| `--no-clutter`            | off     | ignore the land-cover raster, keeping terrain                                                       |
| `--no-link-calibration`   | off     | drop the fitted RSSI correction - a ridge fit over one city's observed links, so a run asking what the ground alone does should say so |
| `--offline`               | off     | refuse network fetches for SRTM and OSM; use only what is cached                                    |

`--stretch` is refused on a real-geometry scenario rather than ignored: moving Batumi's nodes apart
makes it somewhere else, and the result would still be labelled `batumi`.

**A noise floor that moves** (§5.8). `--noise-model` sets the *static* floor; these vary it in time.

| Flag                        | Default | Meaning                                                                                          |
| --------------------------- | ------- | ------------------------------------------------------------------------------------------------ |
| `--noise-profile`           | `none`  | `temporal` (smooth field, coherence time), `transient` (episodic and spatial), `periodic` (a regular emitter that wipes whatever is in flight), `both` = temporal+transient, `all` adds periodic |
| `--noise-sigma-db`          | 3.0     | standard deviation of the temporal field                                                          |
| `--noise-tau-ms`            | 500     | coherence time of the temporal field. **This is the knob that sets how much longer frames suffer** - a frame spanning many τ meets the worst of many excursions; one inside a single τ meets a flat offset |
| `--noise-transient-per-hour`| 6.0     | transient excursions per hour, mesh-wide. Inert unless the profile includes `transient`            |
| `--noise-transient-db`      | 8.0     | depth of one transient excursion, before its own 0.5-1.5x spread                                  |
| `--noise-transient-ms`      | 30000   | how long one transient excursion lasts                                                            |
| `--noise-transient-radius`  | 0.35    | radius of one excursion as a fraction of the area's side, before its spread                        |
| `--noise-pulse-interval-ms` | 10000   | period of the `periodic` emitter                                                                   |
| `--noise-pulse-ms`          | 200     | how long it holds the channel each time it fires                                                    |

**Tropospheric ducting** (§5.9). Not noise - the propagation path improving.

| Flag              | Default | Meaning                                                                                            |
| ----------------- | ------- | -------------------------------------------------------------------------------------------------- |
| `--duct-per-hour` | 0.0     | ducting episodes per hour. **Not a free gain**: read `ducted_receptions` beside `lost_to_collision` |
| `--duct-gain-db`  | 20.0    | signal a duct adds at its peak; each episode draws half to full of this                             |
| `--duct-ms`       | 1800000 | how long one episode lasts                                                                           |

`mesh.break_mesh(mode, count)` offers `bridge`/`routers`/`degree`/`random`/`split`, and `take_down`
deliberately does **not** remove the node from anyone else's NodeDB - failure is not broadcast, so the
rest of the mesh keeps believing routes through a node that has gone. Not yet exposed as a flag.

### 4.6 The archive

| Flag                  | Default     | Meaning                                                                                                                |
| --------------------- | ----------- | ---------------------------------------------------------------------------------------------------------------------- |
| `--protocol`          | off         | arms: `sketch`/`sr` (A), `detector` (B, sketch on demand), `enum` (C), `chain` (D), `coded` (E, random linear combinations); `none`/off is a plain mesh and the command's default |
| `--baseline`          | off         | no servers **and no observers** - a plain mesh. `--protocol none` is the paired control; this is the unpaired one     |
| `--servers`           | 3           | archive count                                                                                                          |
| `--place`             | `spread`    | see §5.11. Placement draws from its own RNG stream, so a randomised strategy carries the same offered load as the control - it did not before 1.1.0 (TRAPS.md #12) |
| `--hops-apart`        | 3           | target separation for `hops-apart`                                                                                     |
| `--place-stride`      | 3           | the step `--place every-nth` takes along the mesh's principal axis                                                      |
| `--bucket-mode`       | `local`     | `local` is what the firmware does; `global` is a labelled fiction; `time` and `window` need no agreement. Arm C forces `local` (the authority's counters) |
| `--capacity`          | 4           | sketch capacity; arm A's advert is capacity 4                                                                    |
| `--window-size`       | 32          | objects in the sliding window                                                                                          |
| `--time-bucket-s`     | 1800        | window width for `time`                                                                                                |
| `--short-id-bits`     | 32          | sketch member width                                                                                                    |
| `--short-id-salt`     | `none`      | `none` is the firmware; `per-advert` draws a fresh 16-bit salt and charges it in the advert                            |
| `--scratch-promotion` | `on`        | promote live-heard scratch text into the reconciled bucket so a follower does not fetch it back; `off` is the pre-fix run |
| `--ground-collision`  | off         | force the first two objects onto one unsalted short ID, for the collision arm                                          |
| `--signed`            | off         | the designated archives run BALANCED rather than the mesh policy, so their broadcasts carry the 66-byte field; every other node keeps `--signature-policy` (COMPATIBLE sends none) |
| `--trigger`           | `bucket`    | legacy bucket protocol; the D1 arms advertise on an interval tick                                                   |
| `--resolve`           | `hybrid`    | legacy bucket protocol resolution; arm A falls back to arm C on a failed decode                                    |
| `--advert-interval-s` | 3600        | advert tick for arms A and C, and the AIMD floor; 1/h                                                             |
| `--advert-max-interval-s` | 3600    | AIMD ceiling. Only read by `--trigger aimd`                                                                            |
| `--advert-jitter-s`   | 30          | spread on bucket-close. **A bucket seals on a global counter, so every archive fires at once - seconds is too little** |
| `--pacer-interval-s`  | 20          | one served frame per archive per this many seconds; firmware default, shared by every serving path             |
| `--pacer-window-s`    | 600         | sliding window for `--pacer-max-frames`                                                                         |
| `--pacer-max-frames`  | 0           | served frames per archive per window; 0 is the firmware’s uniform spacing with no count cap                     |
| `--pacer-budget`      | `firmware`  | `firmware` = 20 s uniform; `d11` = 10 s and 30 per 10 min                                                       |
| `--coded-interval-s`  | 60          | arm E's bucket-combination cadence                                                                            |
| `--retention-rows`    | 1000        | archive row cap; the oldest inserted rows are trimmed first                                                    |
| `--clock-skew-ms`     | 0           | standard deviation of a deliberate per-archive clock offset, for D3/M9                                        |
| `--clock-rise-h`      | empty       | hour the host clock first reaches NTP; below it the archive probes at most every 10 min, and the rise starts a heal sweep |
| `--enum-advert-sketch`| on          | charge arm C's advert the firmware's 16-byte capacity-4 sketch; `--no-enum-advert-sketch` is the plan's sketch-less C |
| `--archive-frame-slots`| 2          | reassembly slots on an archive; the firmware default is 2, the plan's 16 is a flag                            |
| `--advert-transport`  | `broadcast` | or `dm` to each known peer                                                                                             |
| `--provide-transport` | `dm`        | `broadcast` (everyone may file), `addressed` (routed, but channel-readable and filed by overhearers), or `dm` (addressee only; the counterfactual) |
| `--overhear-fraction` | 1.0         | share of ordinary nodes that file an overheard SF++ item frame; archives always file                                   |
| `--reply-hop-limit`   | `fixed`     | `request-plus-1` / `request-plus-2` size a broadcast item-frame reply from the request's hops taken; `fixed` keeps the operator limit |
| `--sfpp-hop-by-reach` | off         | item frames take the requester's hops taken + 1 instead of the operator hop limit |
| `--sfpp-relay-dedupe` | off         | a relay drops an SF++ item frame it already relayed (same message hash and frame) inside 10 s |
| `--advert-hop-limit`  | `fixed`     | `peer-table` sizes a broadcast advert from the farthest known peer archive's hops plus one; `fixed` keeps the operator limit |
| `--advert-cadence`    | `fixed`     | `scaled` doubles the advert interval after a matching, hole-free interval up to 8x and resets on a mismatch, an open hole or a new peer |
| `--track-detection`   | off         | record time from an object appearing at one archive to another first asking for it                 |
| `--peer-expiry-s`     | 7200        | with `--advert-hop-limit peer-table`, forget a peer archive not heard for this long                                  |
| `--serve-once`        | -           | unset follows the ledger default (skip under `--mvp`); `off`, `skip` or `broadcast-once` names it                     |
| `--serve-cooldown-s`  | 900         | serve-once cooldown; 0 is off                                                                                          |
| `--hole-ledger`       | off         | schedule repair from the firmware's hole ledger; off keeps today's pull scheduling                                     |
| `--retry-jitter`      | off         | jitter the hole ledger's retry backoff inside [base, max], mirroring firmware S3                                     |
| `--listing-cooldown-s`| 900         | with `--hole-ledger`, one whole-window listing per this cooldown                                                       |
| `--resend-missing-only` | off       | with the hole ledger, a retry asks only the IDs still missing rather than the whole first frame                       |
| `--overheard-recheck` | off         | after an overheard fill completes a pull, re-check the peer's advertised summary and open a listing hole if it still differs |
| `--queue-busy-advert` | off         | queue an advert that arrives mid-exchange and pull the behind bucket next, instead of dropping it                      |
| `--window-aware-capacity` | off     | size the whole-window sketch as `max(writes, min(window count, 48))` and enable the known-over-capacity decode skip; on with `--mvp`, `--no-window-aware-capacity` is the write-driven control |
| `--mvp`               | off         | the shipped MVP as one switch: the ledger, serve-once, both cooldowns, window-aware capacity, the over-capacity skip, addressed items, and the 20 s / 30-per-10-min serve pacer drained round-robin with a fair share |
| `--preload-drop`      | 0.0         | bench warm start: share of the shared preload each archive drops, seeded per archive and only where another reachable archive keeps the object; 0 is off |
| `--decoder` | unset | `native` (the default) is the firmware's C++ PinSketch over a pipe; `python` forces the transcription, which `test_native_sketch` proves is the same decoder, for a comparison arm |
| `--allow-python-decoder` | off      | fall back to the Python sketch decoder when the native one cannot be built or loaded; without it that failure stops the run |
| `--allow-dirty` | off      | run a campaign or bench cell from a dirty tree; the result records `dirty=true` and is not quoted as frozen |
| `--replay-ordering`   | `tip`       | `heard` files a replay by its `heard_ago_s` into the receiver's own stream                                             |
| `--replay-tile` | unset | repeat the replay and the observer uptime mask this many times back to back, or `auto` for as many as the run needs; tile 0 is the untiled replay, later tiles keep each row's source, host and position key and take their own occurrence ref for demand, text and clone draws; masks are half-open and merged across seams; the run document records `coverage.tiling` |
| `--position-truth` | `packet` | `common` draws each origin's position changes from one stream keyed by origin and candidate ordinal, so a suppressed or retried send cannot move the truth; `packet` draws them from the packet id |
| `--position-priming` | off | treat the warm-up as priming: every eligible relay keeps a shadow dedup history and each sender its stationary-floor state, nothing is dropped or held back, and the arm's dedup, share and floor take effect at the warm-up's end; the run document records `treatment_boundary` with a state digest that every arm of a world, lead and seed must share; needs `--warmup-hours` |
| `--position-freshness` | off | from the end of the warm-up, per origin and receiver pair: age of the last fix at each check, share younger than 15 min, 1 h, 6 h and 24 h, missing-fix share, never-reached pairs, time to a first fix and to a changed position (censored counted), for all receivers and the weakly connected quarter; needs `--position-truth common`; recorded as `position_freshness` |
| `--position-freshness-check-s` | 900 | seconds between freshness checks |
| `--sr-retries`        | 2           | retries per addressed hop                                                                                              |
| `--chain-walk-cap`    | 4.0         | abandon a chain walk after this many round trips per object                                                            |
| `--backlog-limit`     | 100         | a follower more links behind than this dumps its chain and restarts from the tip                                       |
| `--rebroadcast-timeout-s` | 3600    | re-inject a recovered original only if it is younger than this                                                         |

### 4.7 Run control

Two knobs are environment variables rather than flags, because they configure where the process looks
rather than what it simulates:

| Variable | Default | Meaning |
| --- | --- | --- |
| `SFPP_SCENARIO_CACHE` | `cache/` beside the vendored tree | where map payloads, SRTM tiles and clutter grids are cached, shared with `loraMesh.py`'s own fetches. **Set it per job on a shared runner**: two CI jobs left on the default race to write the same mirrored CSV |
| `MESHTASTIC_FIRMWARE_ROOT` | sibling checkout, then give up | where `sfpp.check_oracle` finds the firmware source to compile against - see §9.2 |

| Flag          | Default | Meaning                                            |
| ------------- | ------- | -------------------------------------------------- |
| `--hours`     | 72      | simulated duration                                 |
| `--seed`      | random  | omit to draw and record one                        |
| `--repeats`   | 1       | **seed** repeats, not packet retries               |
| `--observers` | 6       | ordinary nodes instrumented for the bystander view |
| `--out`       | -       | JSON path. The report lands in `reports/` and the charts in `figures/` beside it |
| `--label`     | -       | free text copied into the report, for telling two runs apart afterwards |
| `--no-charts` | off     | skip chart rendering. The JSON and the text report are written either way |
| `--no-d19-baseline` | off | do not run the paired SF++-off campaign used for the D19 collateral fields |
| `--reception-bin-s` | 0 | bin reception and load into windows of this many **simulated** seconds and keep the series, so a diurnal cycle is readable rather than averaged away. 3600 suits a multi-day run; 0 disables it |
| `--mesh-map`  | off     | draw an SVG map of this run's mesh beside the JSON. **Off by default because it is one file per run** - a Batumi map is about 250 kB, and a swept round is hundreds of runs. Needs `--out` |
| `--frame-trace` | -   | write one ndjson line per transmission from the delivery model: `tx_node`, packet id, kind, length, start/end and each audience node's outcome (`received`, `ignored_relay`, `collision`, `half_duplex`, `phy`, `noise_floor`, `offline`). Off by default |
| `--unseen-traffic-scale` | 0 | load-only external frames charged as the `rx_unseen` breakdown category from a per-node target map, in deterministic hash order and without using the shared RNG; 0 is off and leaves the channel rings and report keys unchanged |
| `--unseen-traffic-target-file` | - | JSON mapping world node indices to target channel-time points at scale 1; required when `--unseen-traffic-scale` is above 0 |
| `--unmeasured-links` | off | add the deterministic load-only sub-noise pair population from the topology's `radio_model.path_loss` fit: frames crossing decode sensitivity charge `rx_all`, never deliver or change hearings |
| `--unmeasured-density` | 1 | share (0-1) of unlinked ordered pairs kept by deterministic pair hash |
| `--unmeasured-fade-db` | 2 | per-frame fading spread in dB for the unmeasured population |
| `--unmeasured-shadow-db` | 18.728 | per-pair static shadowing spread in dB around the path-loss median |

---

### Summarising a D1 results directory

```bash
python3 -m sfpp.summarise_d1 --dir /home/user/Meshtasticatom-sim-results/d1-arms-<sha>
```

It prints one row per scenario × preset × arm × transport × bucket scheme × coordination (mean
over seeds) with M13 p50/p90, total sync airtime and bytes, M14 share/lag, bystander pickups, D19
never-held share, coverage p10, live-text delta and busiest-node p90 delta, and a PASS/FAIL against
the proposed D19 values (loss ≤ 5%, coverage p10 ≥ 0.90, live p10 drop ≤ 0.01, busiest p90 rise
≤ 2 points). It then prints paired 95% intervals over seeds for every arm against arm C and against
the oracle. A result that is dirty or lacks `sim_version`/`transport_commit` makes the whole
directory refused.

### The D1 arms campaign

`sfpp/run-d1-arms.sh` is the pre-registered D1 sweep as a runnable script, not a block: T2 (N = 1/5/20),
T6, T16 (K = 5) and T7 (2 h) for arms A `sketch`, B `detector`, C `enum`, D `chain` and E `coded`, on
SHORT_FAST and MEDIUM_SLOW, ten seeds, plus `--short-id-salt per-advert` and `--ground-collision`
for A/B/C and sliding windows 16/32/64 for A, `--provide-transport broadcast --behind 1/2/4/8`
for A/B/C/E (passive reception), T17 (`dm` and `broadcast`) for M14, scratch-promotion-off cells for
A/B/C, the authority-mode oracle cells, and the leaderless D18 schemes
`local`/`content`/`time` (with `global` as the shared-counter oracle) with one busiest-archive-absent
cell per scheme. Content buckets are the first byte of the message hash (`CONTENT_PREFIX_BYTES`).
The D18 line cell is a relay-only T2: `--topology line --servers 2 --behind 1 --extra-loss 0.05`,
with the two ends as writer and target and the ordinary line nodes relaying. `TIER=d18` runs the pre-registered D18 matrix instead: four bucket modes against the
oracle, each at 5% loss and with `--reorder-ms 5000` (`--clock-skew-ms 600000` for time), plus T7
convergence/fill/absent cells and the passive content variants. T2 runs four archives so an absent
busiest is neither writer nor target; the bench scenarios exclude it from writer, targets and
followers. `--change-adverts` queues one advert per changed bucket, floored at half an
`EnumInterval`, and `bucket_convergence`/`bucket_fill` in each result are how the per-bucket summary
and fill are read. The enum advert carries the firmware's 16-byte sketch by default; the receiver
decodes it, promotes what it already heard live, and closes with no enum request when nothing is
missing. `--no-enum-advert-sketch` is the sketch-less comparison; `--sketch-capacity 4|8|16` prices the
advert sketch. `--object-time stamped` carries a first-hearer stamp and re-files on a lower one,
`--retention-hours 24,48,72` sets per-archive time retention, and `--window-hours`/`--window-margin-s`
add the W-scoped bucket/window/hole-age metrics; `TIER=retention` is the Q2b matrix. Under `--mvp`
each row also carries the firmware's own clock margin, which narrows the window's far edge; a row
no clock can date is left out of every comparison and evicted first (`--row-age-uncertainty-s`,
`--no-time-reference-fraction`). At this firmware SF++ archives text only: `content_class` and
`archived_classes` are the absent fields for text, an advert/listing/request naming another class is
ignored, and an item frame carrying an advert-only field is refused. Archiving other classes,
advertising a class by setting or by request, and per-class summaries/listing/item requests are in
the plan but not in this firmware, so the simulator does not model them. `--pull-retry`
remembers a failed enum pull and retries it at 30 s doubling to 5 min, eight attempts, on the timer
and on the next advert from that peer, giving up past W. It is refused with `--advert-arm W`: the
window exchange has no failed-pull backoff in this simulator, and a silent no-op would let a
campaign believe it was modelled. `--window-summary directed|broadcast` adds a
compact W summary to each advert and requests per-bucket digests on a mismatch; `--listen-only-archives N`
marks the last N archives passive.

**Whole-window exchange model limits.** The exchange follows the firmware's one-exchange-per-archive
shape and its 15-minute idle expiry in both non-`global` modes, and `per-node-suppress` reproduces
1.53.0 including the deadline refreshed on every send. Two firmware behaviours are not modelled:
a suspected short-ID collision on the window bucket does not suppress its summary until the pair
changes (B-R2), and an exchange that expires does not accept late item frames for five minutes
afterwards, nor does a received item frame refresh the idle clock (B-R3). The standard cell relies
on neither, and they are recorded rather than assumed.
It writes one JSON per run under
`/home/user/Meshtasticatom-sim-results/d1-arms-<short sha>/`, skipping a file that already exists.
Each on-run is paired with an off-run that replays the same scenario events and targets with no
servers. The on result records its roles; the off run reads them via the bench's roles-from option, and the
summariser refuses a pair with different role lists. A baseline replay takes `--role-archives` and
`--role-authority`; the bench passes them from the on result's `roles` via its own roles-from option. T2/T16 D19 is explicitly unscored because
their ordinary population includes the deliberately-behind targets. `SMOKE=1` runs one seed of every cell type on and off from a clean tree, prints
`SMOKE ran=N failed=M`, and exits nonzero on any failure; a snapshot requires `failed=0`.

```bash
bash /home/user/Meshtasticatom-wt/sim-current-reality/sfpp/run-d1-arms.sh
```

about 4000 results (each with a paired SF++-off run, so about 8000 campaigns). The runner prints an
estimate; at PARALLEL=2 tier 1 (M13, T17/M14, D18, T7 24 h D19) is about 4.8 h wall-clock on a quiet machine (most T2/T6 runs are a second;
T7 and the MEDIUM_SLOW arms are the slow tail), and well under 200 MB peak per campaign; every run is
launched under `MemoryMax=1500M` and `MemorySwapMax=512M`.

---

**A damaged warm start.** `--preload-drop F` (bench, default 0) starts each archive from the
shared preload with its own seeded share F of the objects removed, so the archives hold different
holes and must repair them from each other; `preload_dropped` records how many each lost. Every
hole is repairable by construction: each object has a keeper archive in its archive component, no
archive drops an object it keeps, and an archive that cannot reach the keeper keeps the object too,
so an archive with no reachable peer drops nothing. The preloaded objects are not scored texts;
their repair is reported separately as `history_repair` (README 7.9), never as scored repair. It is
refused on the chain arm, whose link walk depends on the whole preload.

**What the three provide transports model.** `--provide-transport` decides how A/B/C serve item
frames, lists and sketches. `dm` addresses them to the requester only; the simulator walks the
shortest link path and sends one transmission per hop, each named to the next hop with hop limit 0,
so no flooding relay exists and no neighbour reads or files it. No encryption is modelled on that
path, neither PKI nor channel, so the firmware's +16 B PKI overhead is not charged: `dm` is the
counterfactual D26 retired, kept so its cost can be compared. `addressed` is D26's model: the same
addressed path, but channel-encrypted in the firmware's sense, so every node in range can decode it
and the ones that run the filing logic file it. The path itself is chosen by `--dm-transport`:
`hop-by-hop` by default, `flood` under `--mvp` (the firmware's addressed frame floods within its hop
limit), or `transport` for a routed DM. Archives always file; ordinary
nodes file a share set by `--overhear-fraction` (default 1.0, every node, which draws nothing and
leaves a run unchanged). `broadcast` sends the frame to everyone and lets every node file it; the
requester suppresses its own pending exchange when a broadcast answer arrives. New tiers use
`broadcast`; the uk-mesh-region tier runs it as the standard arm, with `addressed` and `dm` beside it.

**The relay-cost hop arms.** Off by default. `--reply-hop-limit` applies to a broadcast item-frame
reply to an item or frame request: `fixed` keeps the operator's limit, while `request-plus-1` and
`request-plus-2` use the request's hops taken plus one or two (the received packet's
`hop_start - hop_limit`; on the addressed hop-by-hop request path, the length of the path it
walked). `--advert-hop-limit peer-table` gives each archive a table of the peer archives it hears:
hops away from their adverts, an advert-loss estimate from gaps in their sequence byte (the
buddy-push loss rule), and last heard. The advert then goes out at the farthest peer's hops plus
one; before any peer is heard, or after every peer has been silent for `--peer-expiry-s`, it falls
back to the operator's limit. A result with either arm on carries `relay_hops`, including the
learned table.

**The SF++ relay dedupe.** Off by default. `--sfpp-relay-dedupe` lets an ordinary relay drop an
item frame it already put on air for the same message hash and frame position inside 10 s, so a
second copy arriving by another path is not repeated. It is a per-node table of the last few
frames; the firmware analogue is 8-16 entries of (message hash, frame) and a timestamp (about
0.4-0.8 KB) with the same window.

**Advert cadence.** `--advert-cadence fixed` is the shipped interval. `scaled` doubles it after
each advert while every peer heard since the previous advert advertised a matching summary and the
archive has no open hole, up to 8x the base interval, and returns to the base on any summary
mismatch, any open hole or a newly heard peer. It never schedules an advert per hole; a hole only
resets the interval. `--track-detection` records the time from an object first appearing at one
archive to another archive first asking for it, for the cadence campaign's latency row.

**Serve-once.** Off by default. `--serve-once skip` is the firmware's rule: when an archive is
asked for a short ID it has already served or queued to a different requester inside
`--serve-cooldown-s` (default 900 s, 0 off), it skips it, because the addressed item frames were
overheard and filed by the neighbours. It records that refusal; a requester it refused that asks
again for the same short ID and window inside the cooldown is served exactly once more, because it
evidently missed the overheard copy (bench T22). A later ask by that retried requester inside the
cooldown is refused without a new mark. A requester not yet refused is still refused once, the same
requester that was served may ask again and is served, and an item request's IDs are de-duplicated
before serving so a repeated ID cannot spend its own refusal. A broadcast serve follows the same
rule: it refuses another requester once, then serves its re-ask once. With the `addressed`
transport the item frames are addressed to the requester and filed by every in-range node running
the filing logic.
`--serve-once broadcast-once` keeps the first addressed serve, but the first different requester
inside the cooldown gets one broadcast serve of the object to everyone instead, after which the
cooldown blocks every requester. A result with the arm on carries `serve_once`, and every result
counts `serve_once_skipped` and `serve_once_broadcasts`.

**The hole ledger.** `--hole-ledger` (off by default) hands repair scheduling to a transcription of
the firmware's `SfppHoleLedger.{h,cpp}`. An advert or listing only notes holes (one entry per
missing short ID, with its sources) or adds a source; it never sends and never resets a backoff. A
10 s tick asks the ledger for the oldest due hole, chooses the source asked least, and sends one
request for it; the hole stays in flight until an object fills it or its progress deadline passes,
when the delay doubles from 30 s to a 2 h cap with no attempt limit. `--retry-jitter` (off by
default) draws each backoff from within +/-25% of that delay, clamped to [base, max], from a
per-archive seeded stream. A hole is dropped only when its object ages past the archive's window. When every source is struck the hole is quarantined, counts
as matched in the summary comparison, and a new source revives it once. An undecodable mismatch is
a listing hole with short ID 0 under the same rules. The result carries `hole_ledger` with each
archive's hole and quarantine counts. The whole-window exchange is the modelled path.

The wiring follows `sfpp-step12`: an undecodable mismatch notes a listing hole only when the peer
is not already an open or in-flight hole's source; a listing adds holes with no delay when it
answered us, or after `2 x (ids + 1) x drain interval + 30 s` when overheard; every frame from a
source extends its in-flight deadline, and a deadline with no frame fails the hole and doubles the
backoff. A ledger pull is over the whole window, so its item request names no bucket and the peer
searches its whole store by short ID. A source that fails twice while another remains is struck, a listing cooldown defers a
second listing without spending an attempt, an object that fails the broadcast filing check strikes
its source for every ID of the request, and a collision probe whose checksum still differs
quarantines the listing hole. With the ledger on, serve-once skip, window-aware advert capacity and
the known-over-capacity skip are the model's MVP defaults.

**The MVP preset.** `--mvp` sets every mechanic the shipped firmware runs, and records what it
meant as a `mvp` block in the result: `--hole-ledger`, `--serve-once skip`, `--serve-cooldown-s
900`, `--listing-cooldown-s 900`, `--window-aware-capacity` (which also turns on the
known-over-capacity decode skip), `--provide-transport addressed` and `--dm-transport flood`. The
utilisation gate is part
of the same preset. It also sets the serve pacer to 20 s with 30 frames in any rolling 10
minutes, and serves queued requesters round-robin, each capped at 30 divided by the number of active
requesters in its own 10-minute window; a frame is charged only when it is sent. The comparison
window is anchored to the last 300 s boundary with the margin, and an advert is tested one quantum
either side before decoding, so two archives that straddle an edge compare the same set. The advert
declares the interval one more requester would see (the round-robin drain or the serve window's fair
share, whichever is slower) as a pacing class, and a requester's progress deadline is `2 x (frames
+ 1) x max(own drain, declared) + 30 s`, extended on every frame. A gate-refused advert is retried
60 s later instead of waiting out the whole advert interval. The hole ledger also keeps the
firmware's per-peer budget: 12 requests per 10-minute window, halved for each recent strike to a
floor of 1, with one strike decaying per whole hour; a request is charged only when it is sent, and
a hole whose sources are all out of budget waits rather than being quarantined. Each peer also
carries the firmware's measured loss: inbound from advert gaps once its median-of-seven cadence is
known after three gaps (gaps of at least 60 s, at most 8 misses per gap), and round trip from only
what the asked peer delivered. A peer is rated at 3 samples and counts as 50% until then; sources
are asked lowest loss first, and a failed request backs off up to twice as long, capped at 2 h. Two
strikes demote a peer below every measured source; the demotion decays with the strike count and is
lifted by a pull that peer actually filed. A quarantined hole whose source peer's advert proves it is
the only remaining difference settles into the summary as matched, using that advert's matched
quantum shift, so the two archives stop chasing it; a new source revives the hole and removes the
settled row. With
`--hole-ledger`, the sketch is sized from the window it covers, `max(writes, min(window count, 48))`,
rather than from writes alone (the firmware's `sfpp_window_capacity`).

The bench result carries `bystander_pickups`, `per_node_pickups` and
`follower_airtime_percent` for every non-authority node, which is how the behind-follower sweep is read.
Every T2 result carries `m13_catchup_s_p50`/`p90` per behind node. T17 reports `m14_share` and
`m14_when_p50_s` for the listen-only third node. Every result JSON carries `sim_version`,
`transport_commit` and `dirty`, and `bench.py` refuses a dirty worktree unless `--allow-dirty`.
`--first-held-out PATH` (bench only, default off; `auto` writes `<out>.firstheld.json.gz` beside
`--out`) also writes, for every node, when it first held each scored text and by which path, as
gzip JSON: `texts` lists the scored texts in composition order with `compose_s` and `sender`, and
each entry of `nodes` holds the indexes into `texts`, the seconds of first holding (`t_s`) and one
letter per text for the path: L heard on the air, O composed at that archive, P promoted from
scratch, R received in reply to its own request, H overheard (a frame sent to another node).

**The campaign stamp.** The runner builds the native decoder, then computes a stamp (the commit
plus a sha256 over every `sfpp/*.py` and the built `sfpp/oracle`) and writes it to
`OUT/manifest.json` before the first cell; the build comes first because the stamp covers it. Each
cell recomputes the stamp at its start and its end and records `stamp_start`, `stamp_end`,
`stamp_ok` and `invalid`; a change between the two, or a difference from the manifest, makes the
result invalid and stops the campaign. The runner, `bench.py`, `campaign.py` and `sweep.py` refuse
to start on a dirty tree unless `ALLOW_DIRTY=1` / `--allow-dirty`.
`python -m sfpp.scorecard paired` refuses to pool invalid results, results whose start and end
stamps differ, or results with different stamps, and names the mismatches.

**Controls.** `CONTROLS=off,noabs` (default none) adds a control cell to every cell of any tier.
`off` runs the cell again with the protocol off on the same nodes (`--baseline --roles-from`; what
`PAIRED=1` always did). One off control is shared by every arm of one seed and world, named
`<world>-off`: the world is the scenario, preset, seed, tag and the options other than
`--provide-transport`, so the dm, addressed and broadcast arms of one cell share it, and a tier may set
`CONTROL_KEY` to name the world itself. `noabs` runs a T2 or T7 cell again with nobody away
(`--no-absence`; named `<cell>-noabs` and kept per arm, since the absent-arm's repair is what it is
a control for), so what an absence costs is the difference between the two.
`--no-absence` (bench only, default off) leaves everyone on the air: T2 takes no archive off the air
and a replay ignores `--away-archive` and `--away-h`, T7 has no power cycles, and the other
scenarios refuse it. A protocol-off replay takes the node the protocol would have run on away at the
same hours, so the control sees the same absence.

**The uk-mesh-region tier.** `TIER=ne` runs the standard uk-mesh-region cell (the cal4c topology, the busiest
eastcoast-mesh 24 h, archive 0 away from 6 h to 12 h, the whole-window advert with adaptive capacity and item
dedupe, as the light runs did) with broadcast item frames for `UK_MESH_REGION_SEEDS` (default `1 2 3 4 5`) and
its off and no-absence controls, and the same cell with addressed and dm item frames. `UK_MESH_REGION_UNIQUE_SEEDS`
(default none) adds the same day replayed without its repeat receptions (§5.12), also with broadcast
item frames, with its own off control. `UK_MESH_REGION_TOPOLOGY`,
`UK_MESH_REGION_REPLAY` and `UK_MESH_REGION_REPLAY_UNIQUE` name the files (defaults under `~/mesh-corpus/uk-mesh-region/derived/`).
A result of a run on a topology file or a replay names each by path, size and a prefix of its
sha256 (`inputs`, §7.9).
The advert rotates one bucket per `EnumInterval` over the firmware's bucket array; empty slots
consume their turn. `--bucket-slots N` fixes the array size for calibration. `--chain-link-bytes 46` sets the
calibration link frame, and `--chain-scratch off` forces the link walk instead of scratch. `--advert-rotation 8f` puts the newest-changed bucket first and lets a follower
pull the newest bucket it lacks from any advert carrying a higher tip. The firmware default drops
an advert that arrives while an exchange is open; `--busy-adverts 8g` queues the behind bucket and
pulls it next under the pacer, and `--queue-busy-advert` does the same for the firmware queue being
tested. `--overheard-recheck` re-checks the peer summary after an overheard fill, and
`--resend-missing-only` asks only the IDs that are still missing on a retry.

`PARALLEL=N` runs N cells at once; on and off cells are claimed separately through
`sfpp.runner`, which owns a token in `OUT/.claims/<cell>/owner` and takes a stale claim over with
an atomic rename. A cell is hard-limited to `CELL_TIMEOUT_S` by both `timeout` and
`RuntimeMaxSec`, and a signalled cell stops its scope before releasing the claim. Each cell's
scratch directory is `OUT/.tmp/<cell>` (exported as `TMPDIR`) and is removed when the cell ends,
success or failure. Results are written `.tmp` then renamed. `VERIFY=1` lists the expected on/off
cells to `expected-<tier>.txt`, accepts a parsed result with `scenario`/`sim_version` even when an
older failure line survives, and reports every missing, invalid or duplicate result. A duplicate is
either two files for one cell or two differently named on-cells of the same arm, at least an hour
long and with real protocol activity, whose measured outcome is identical; `DUP_MIN_HOURS` raises
the runtime floor. The end-of-campaign verification is fatal. `TIER=1|2|all` puts Tom's metrics first for every
seed; `TIER=calibration` runs the 3-node bench shape separately. The script prints its estimate before running.
`run-d1-arms.sh` takes `ROOT` and `OUT` from the environment; `OUT` defaults to
`d1-arms-<short sha>`. Every JSON also carries `d19`: coverage p10, never-held share, live text p10 and mean
and busiest-node `node_channel_util_percent` p90 at W = min(24 h, run), plus the paired `d19_off` and
`d19_delta`. A no-absence run records `no_absence: true`.
Leaderless is the default (`--coordination leaderless`); `--coordination authority` is the oracle
cell. `--bucket-mode content` numbers by a hash prefix; `--absent-busiest` takes the highest-degree
archive off-air for the whole run.

---

## 5. Topologies and placements

### 5.1 Mesh shapes - `--topology`

Omitted, the campaign command stands on the committed synthetic reference world
(`sfpp/worlds/reference/`, generated by `python -m sfpp.reference_world`): 132 nodes shaped like
the observed uk-mesh-region mesh, with no real positions. `--topology uniform` is the old generated
control; every explicit shape below needs `--nodes` and `--area`.

At 60 nodes, seed 990001, 8 km:

| Value       | Shape                          | Degree     | Diameter | Why it is a different question                                                    |
| ----------- | ------------------------------ | ---------- | -------- | --------------------------------------------------------------------------------- |
| `uniform`   | Poisson-disc across the square | 8.7         | 7        | the control, and the only shape rounds one and two ever ran                       |
| `clustered` | _k_ towns, sparse between      | 20.4        | 5        | what most regional meshes look like; between-town links are the bottleneck        |
| `corridor`  | long and thin, aspect 6:1      | 8.4         | 12       | a valley or coast road; hop limit binds hard, placement is nearly one-dimensional |
| `hub`       | dense core plus radial spokes  | 18.2        | 5        | the core hears everything, the spoke ends almost nothing                          |
| `chain`     | towns strung in a line         | 10.6 @16 km | **11**   | **the way to build a mesh wider than any hop limit that stays connected**         |
| `line`      | evenly spaced along one axis   | 1.9 @20 n  | **19**   | manufactured: each node in contact with its neighbours and nobody else            |
| `mixed`     | drawn from the seed            | -          | -        | a sweep samples across _shapes_ rather than draws of one shape                    |

**`line` is a manufactured mesh, not a shape anybody has.** The spacing is not a distance in metres
but one in dB: `mesh.line_spacing()` bisects the run's own link budget for the distance whose
neighbour margin equals the second neighbour's deficit, so the answer follows `--preset`,
`--tx-power` and `--path-loss-model` rather than being tabulated. An octave of distance is all the
room there is - about 13 dB at a suburban exponent - so each margin is only half of it, and 6 dB of
per-pair shadowing would take second neighbours in and neighbours out again. Pair it with
`--no-link-shadowing` or the shape is a claim the mesh does not keep. `--area` decides nothing here
except where the line sits, and `mixed` never draws it: it is a controlled experiment, not a sample
of what meshes look like.

**Use `chain`, not a stretched `uniform`, for wide meshes.** Stretching a uniform field far enough to
exceed seven hops fragments it: at 16 km with 60 nodes it falls into 15 components at degree 2.6,
where `chain` over the same span stays in one piece at degree 10.6 with a diameter of 11. A diameter
measured across a fragmented graph is the diameter of whichever fragment the walk started in.
`link_stats()` reports `components`, `largest_component` and `connected`, and `diameter()` returns
`None` rather than a misleading number when the mesh is not connected.

### 5.2 Adversarial meshes

Most named mixes describe a mesh somebody has. These describe one nobody would build on purpose, and
exist to find the floor a design has to clear rather than to predict a deployment.

| Knob | Value | What it removes |
| --- | --- | --- |
| `--role-mix no-mute` | 81% CLIENT, 16% CLIENT_BASE, 2% ROUTER, 1% ROUTER_LATE | **`CLIENT_MUTE` entirely.** A fifth of westcoast-mesh does not rebroadcast at all; deleting that is the single cruellest realistic change to a role census |
| `--role-mix all-routers` | every node ROUTER | the contention-window offset a client pays, and every rebroadcast delay with it |
| `--role-placement inverse` | routers on the worst-connected nodes | the operator's judgement - this is what happens when someone flashes ROUTER onto the node they already own |
| `--siting-mix basement-heavy` | 50% basement, 30% pocket, 20% desk | the assumption that nodes are somewhere sensible |
| `--siting-mix worst-case` | 80% basement, 20% pocket | any node that can hear well. **Not a deployment** - a floor |

Measured at 60 nodes, 8 km, seed 9, 6 h, against `westcoast-mesh-2026-08` with `uniform` siting:

| Mesh | Degree | text p10 | median | p90 | node util | transmissions |
| --- | --- | --- | --- | --- | --- | --- |
| baseline | 9.2 | 0.587 | 0.751 | 0.836 | 26.2% | 22 564 |
| no `CLIENT_MUTE` | 9.2 | **0.682** | 0.807 | 0.884 | 27.7% | 25 210 |
| every node a ROUTER | 9.2 | 0.691 | 0.778 | 0.887 | **66.9%** | **58 142** |
| routers on the worst nodes | 9.2 | 0.635 | 0.709 | 0.783 | 23.9% | 22 601 |
| `local-typical` siting | 7.5 | 0.413 | 0.698 | 0.762 | 24.1% | 26 059 |
| `basement-heavy` siting | **1.2** | **0.000** | 0.000 | 0.307 | 0.4% | 11 637 |

Three things worth knowing before using these:

- **`CLIENT_MUTE` is decided by density, not by siting.** Crossed at 80 nodes, 8 h, seed 9:

  | siting | roles | degree | text p10 | median | p90 | cancellations |
  | --- | --- | --- | --- | --- | --- | --- |
  | `uniform` | with mute | 12.7 | **0.768** | 0.848 | 0.900 | 44 359 |
  | `uniform` | no mute | 12.7 | 0.757 | 0.867 | 0.921 | 57 893 |
  | `local-typical` | with mute | 9.4 | 0.361 | 0.691 | 0.754 | 36 509 |
  | `local-typical` | no mute | 9.4 | **0.458** | 0.759 | 0.803 | 41 468 |

  On the dense mesh removing mute costs p10 while raising median and p90 - the well-placed gain and
  the badly-placed lose. On the sparser one it gains p10 outright, and by a lot. Bad siting makes
  the mesh sparser, and a sparse mesh needs every relay it can get, so **`local-typical` does not
  make muting more attractive; it makes it less**. The crossover here sits between degree 9.4 and
  12.7.

- **Duplicate suppression does backfire, and it is measurable.** A relay heard by fewer nodes than
  the one whose rebroadcast it cancels suppresses a broadcast that would have travelled further than
  its own. `cancelled_by_weaker_relay` counts those and `cancelled_reach_lost` sums the neighbours
  given up: on 80 nodes with `local-typical` siting and no mute, **43% of all cancellations are of
  this kind, each costing about 4.8 nodes of onward reach**.

  That is a large number and it is still not decisive - the coverage those relays add outweighs the
  suppression they cause everywhere except the dense mesh above. Read the counters to understand
  *why* an arm moved, not to predict which way it will. `all-routers` is the same trade once more:
  nearly `no-mute`'s reception for 2.6x the transmissions and 67% node utilisation.
- **`inverse` levels rather than lowers**: p10 rises to 0.635 while p90 falls to 0.783. A router on
  a fringe node helps the fringe and stops helping the core. Adversarial for the well-connected.
- **`basement-heavy` does not stress the mesh, it kills it.** Siting gain applies at both ends of a
  link, so two basement nodes are 40 dB down and degree collapses to 1.2. Nothing is delivered
  because there is no mesh left. Use `local-typical` for a hard-but-alive mesh; `worst-case` is a
  connectivity floor, not a traffic experiment.

### 5.3 Can an operator actually administer this mesh?

A configuration change is not a broadcast some nodes may miss - it is a round trip that has to
complete. `--admin-probes-per-hour` sends a PKI-encrypted AdminMessage with `want_ack` to a node at
a chosen hop distance and has the target answer; **either leg failing means the session failed**,
and both have to land inside the firmware's 300 s outstanding-request window (`AdminModule.h:109`).
A session is one thing the operator wanted, so a change pressed twice is one session and not two:
the rates below are per session, over up to `--admin-attempts` presses. At 60 nodes, 8 h, seed 5,
40 probes/hour:

| hops | sessions | attempts/session | took on the 1st press | completed | success | failed |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | 78 | 1.06 | 74 | 78 | **100%** | - |
| 2 | 89 | 1.19 | 75 | 87 | 98% | 2 request lost |
| 3 | 74 | 1.32 | 53 | 72 | 97% | 2 request lost |
| 4 | 56 | **1.70** | 31 | 46 | **82%** | 7 request, 3 reply |
| 5 | 31 | 1.48 | 20 | 29 | 94% | 1 request, 1 reply |

**What distance costs here is repetition, not failure.** Sessions still complete at four hops, but
only 31 of 56 took on the first press and the mesh carried 95 requests for those 56 sessions. That
is the operator's experience: the change takes, after being pressed again. Five hops reads better
than four on 31 sessions - a sample that small moves several points on one outcome, and the
`--admin-max-hops` tail always has the fewest, because few pairs sit that far apart.

**Key availability is not what is measured, and that is deliberate.** Admin authorisation is
`config.security.admin_key[3]` in SecurityConfig (`AdminModule.cpp:184`), which NodeDB eviction
cannot touch, so an authorised operator's key is never the thing in question: both legs compose and
the outcome is timing. Nor would eviction take a key away if it were - a peer dropped from the hot
store keeps its key in the warm tier, in the firmware (`Router.cpp:1265`) and here alike. The probe
does pick targets by *topological* distance rather than by what the source has heard of, so it asks
nodes to administer strangers; that is the case an operator hits, and it costs reach rather than
addressability.

**SIMPLIFICATION: this is one round trip, which is a read.** A *change* is at least two. A
state-changing AdminMessage from a remote sender is refused without a valid `session_passkey`
(`AdminModule.cpp:232`), and a passkey is only ever issued in a response, so the operator fetches
one with a get and then sends the set. The 300 s is that passkey's own lifetime, counted from when
the target issued it, and the target rotates it once it is older than 150 s - one global key per
node, so another operator's request can invalidate a set already in flight. Read a success rate
here as the deliverability of one round trip; a change costs roughly its square. Config payloads
are the smaller simplification: one `set_config` fits a frame, while reading every channel is a
round trip per index.

### 5.4 Presets past the shipped set

`EXTRA_LONG_TURBO` and `EXTRA_SHORT_TURBO` are **not in any firmware build.** They extend the
vendored table's own 500 kHz rows one spreading factor past each end, so a future-mesh block can ask
what a different point on the curve would buy.

| Preset | SF | BW | Sensitivity | Airtime 60 B | Degree | Diameter |
| --- | --- | --- | --- | --- | --- | --- |
| `EXTRA_SHORT_TURBO` | 5 | 500 kHz | −113.5 | 20 ms | 1.4 | fragmented |
| `SHORT_TURBO` | 7 | 500 kHz | −118.5 | 60 ms | 2.2 | fragmented |
| `LONG_FAST` | 11 | 250 kHz | −131.5 | 1264 ms | 8.9 | 7 |
| `LONG_TURBO` | 11 | 500 kHz | −128.5 | 804 ms | 6.7 | 9 |
| `EXTRA_LONG_TURBO` | 12 | 500 kHz | −131.0 | 1509 ms | 8.5 | 7 |

**Sensitivity is extrapolated, not calculated.** The vendored figures come from an external
calculator; across the 500 kHz rows they fall about 2.5 dB per spreading factor, and these continue
that slope. Indicative of direction, not a link budget.

`EXTRA_LONG_TURBO` turns out to be close to a wash against `LONG_FAST`: SF12 at 500 kHz has the same
symbol time as SF11 at 250 kHz, so the extra bandwidth buys back exactly what the extra spreading
costs, and CR8 then makes it slightly longer. Worth knowing before reading the block.

Also: **SF5 and SF6 need an SX126x or SX128x.** An SX127x cannot do them at all, so
`EXTRA_SHORT_TURBO` is not a setting every board could take even if the firmware offered it.

### 5.5 The presets the firmware ships, and the range meshes actually run

A mesh runs **one preset at a time**, so `--preset` is a global and a preset comparison is between
runs, never a mix within one.

The vendored table carried ten presets. `src/mesh/MeshRadio.h`'s `modemPresetToParams` offers
seventeen, and seven of the missing ones are now here - **real, not extrapolated**. Bandwidth,
spreading factor and coding rate are read straight out of that switch; sensitivity is derived as
kTB + 6 dB NF + the demodulator limit for the spreading factor, which reproduces all ten vendored rows
to within **0.041 dB** and is what licenses deriving the rest the same way.

| preset | SF | BW | CR | sensitivity | 60 B | 237 B | note |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `SHORT_TURBO` | 7 | 500k | 5 | −118.50 | 0.060 s | 0.175 s | |
| `MEDIUM_TURBO` | 9 | 500k | 5 | −123.51 | 0.195 s | 0.554 s | **added** |
| `LONG_TURBO` | 11 | 500k | 8 | −128.50 | 0.804 s | 2.377 s | |
| `SHORT_FAST` | 7 | 250k | 5 | −121.50 | 0.120 s | 0.351 s | the fast end of deployed |
| `LONG_FAST` | 11 | 250k | 5 | −131.50 | 1.264 s | 3.623 s | the default |
| `LONG_MODERATE` | 11 | 125k | 8 | −134.50 | 3.805 s | 11.670 s | the slow end of deployed |
| `LITE_FAST` | 9 | 125k | 5 | −129.53 | 0.779 s | 2.217 s | **added** - the `EU_866` default |
| `LITE_SLOW` | 10 | 125k | 5 | −132.03 | 1.411 s | 3.992 s | **added** |
| `NARROW_FAST` | 7 | 62.5k | 6 | −127.54 | 0.529 s | 1.553 s | **added** |
| `NARROW_SLOW` | 8 | 62.5k | 6 | −130.04 | 0.935 s | 2.737 s | **added** - the `EU_N_868` default |
| `TINY_FAST` / `TINY_SLOW` | 7 / 8 | 15.6k | 5 / 6 | −133.6 / −136.1 | | 4.1 s / 11.0 s | **added** |

**Which of these a result should be about:**

- **Deployed meshes run `SHORT_FAST` through `LONG_MODERATE`**, with `LONG_FAST` the default and the
  middle. That is the range `RF-preset` sweeps.
- **Above about 30 nodes nothing slower than `LONG_MODERATE` is used**, and meshes that do use one
  suffer for it. `LONG_SLOW` holds the channel for 21 s at a full payload; §5.8's periodic profile
  shows `LONG_MODERATE` already losing 100% of full payloads to a 10 s interferer.
- **North America is heading for 500 kHz across the board** - `RF-bw500` holds bandwidth there and
  varies spreading factor.
- **Europe stays on 250 kHz and adds the narrow presets.** `EU_866` defaults to `LITE_FAST` and
  `EU_N_868` to `NARROW_SLOW` (`src/mesh/RadioInterface.cpp:144-145`), so a European result covering
  only the 250 kHz presets is a result about the past. That is `RF-eu-presets`.
- `LONG_SLOW`, `VERY_LONG_SLOW` and the two `EXTRA_` presets remain available to `--preset`. A result
  on them is a result about a mesh nobody runs, and the report says so: `outside_deployed_range` is
  null for a combination a real mesh is in and carries a sentence naming the problem otherwise. Not a
  guard - a run may ask about anything - but an out-of-range number cannot then be quoted as though it
  came from a deployed mesh.

The wideLora (2.4 GHz) bandwidths in the same switch - 1625, 812.5, 406.25 kHz - are **not** here,
because the vendored region table has no 2.4 GHz entry to run them against.

**The overlap window is now derived from the preset, not a constant.** It is a bound on how far back
the interferer scan walks the transmission list - a guard on an optimisation, not a modelled quantity;
nothing reads it to decide anything. See *The overlap window* in `TRANSPORT.md` for what it guards
against and how it fails.

It was `MAX_AIRTIME_MS = 20000.0`, justified by a comment claiming "LONG_SLOW at a full payload is
about 6 s". It is **14.3 s**; 6 s is what a 45 B payload costs, and a 0 B frame already costs 2.0 s.
So 20 s was not a wide margin - it sat *under* LONG_SLOW's longest frame and far under
`VERY_LONG_SLOW`'s 28.6 s, and a transmission still in flight past the window was dropped from the
interferer scan. Measured over 8 h at 30 nodes, **`VERY_LONG_SLOW` put 130 of 5669 transmissions past
it** - the longest ones, and so the likeliest to overlap something. (That measurement was taken
before 1.2.0 corrected airtime, so its absolute figures ran high; the shortfall it demonstrates is
larger now, not smaller, because the window's floor did not move.)

One constant cannot be right here: the span across presets is two orders of magnitude. `Mesh` now
sizes its own window at one maximum-length frame plus a fifth, which fixes the slow end and makes the
fast end much cheaper - a `SHORT_TURBO` delivery used to scan 20 s of history to find overlaps with a
0.10 s frame:

| preset | max frame | overlap window |
| --- | --- | --- |
| `SHORT_TURBO` | 0.10 s | 0.12 s |
| `LONG_FAST` | 2.12 s | 2.54 s |
| `LONG_MODERATE` | 7.93 s | 9.52 s |
| `LONG_SLOW` | 14.30 s | 17.15 s |
| `VERY_LONG_SLOW` | 28.59 s | 34.31 s |

### 5.6 The noise floor, and why there were no marginal links

Two questions worth answering together, because one bug caused both.

**Does wider bandwidth model more noise?** Under `--noise-model fixed`, no. Thermal noise is kTB, so
doubling the bandwidth costs 3 dB, and a single constant cannot be right for 62.5 kHz and 500 kHz at
once. The vendored constant is anchored near 100 kHz.

**Does the model work down to the demodulator limits?** The PER curve does - its p50 sits at −17.0 dB
(CR5) to −19.4 (CR8), which is exactly where LoRa stops working, and it is floored at 2% and capped
at 99.5%. But under a fixed floor the simulation never visits that region.

| Preset | BW | Sensitivity | SNR the model computes | True kTB+6 SNR | LoRa limit |
| --- | --- | --- | --- | --- | --- |
| `VERY_LONG_SLOW` | 62.5k | −140.0 | −20.75 | **−20.0** | −20.0 |
| `LONG_FAST` | 250k | −131.5 | −12.25 | **−17.5** | −17.5 |
| `LONG_TURBO` | 500k | −128.5 | −9.25 | **−17.5** | −17.5 |
| `SHORT_TURBO` | 500k | −118.5 | +0.75 | **−7.5** | −7.5 |

The vendored sensitivity table is internally consistent and correct - every "true" column lands on
the demodulator limit. It is the fixed noise floor that disagrees with it.

**This is why there was no marginal link.** With a fixed floor, a LONG_FAST link at sensitivity
computes SNR −12.25 dB and decodes 96% of the time - 5 dB into the flat top of the PER curve. With a
thermal floor it computes −17.5 dB and decodes **39%**. The threshold lands on the curve's knee
instead of past it, which is where links that work a third of the time come from.

| Preset | success at sensitivity, `fixed` | `thermal` |
| --- | --- | --- |
| `LONG_FAST` | 0.964 | **0.388** |
| `LONG_TURBO` | 0.995 | **0.386** |
| `EXTRA_LONG_TURBO` | 0.974 | **0.095** |
| `VERY_LONG_SLOW` | 0.058 | 0.097 |

The link *graph* barely moves between the two, but not for the reason it used to. The threshold is
now `effective_sensitivity` - `max(datasheet, floor + the SF's required SNR)` - so it *does* consult
the floor. It happens to land within 0.02 dB either way at LONG_FAST, because the datasheet figure
was itself kTB + 6 dB NF + the SF11 requirement, so the two agree by construction wherever the
measured floor is quieter than a real one. Degree, diameter and the margin bands are therefore
practically identical across `--noise-model`, and delivery is what changes. Where the floor is
*louder* than thermal - a measured one, as Batumi's −110.5 dBm is - the graph does move: that
correction alone took Batumi from 4813 directed links to 3754.

**Everything measured before this defaulted to `fixed`**, including all of round five, and is
optimistic about weak-link delivery by the margin above. The turbo presets are the worst affected.

### 5.7 Stretch: distance as its own variable

`--stretch k` multiplies every distance in the mesh by `k`, about the centroid, after the points are
drawn. `--area` cannot do this: changing the area redraws the placement, so an 8 km mesh and a 16 km
mesh at one seed are two different meshes and the difference between them is a different draw as much
as a longer link. A stretch keeps node *k* the same node in the same arrangement. It consumes no
randomness, so every arm of `MS-stretch` carries the identical traffic schedule.

**Quote the result against the unstretched link set, not the live one.** The share of live links that
are bad *improves* at high stretch, because the worst links stop being links:

| stretch | live links | below 50% delivery | share of live links | per 1000 ordered pairs |
| --- | --- | --- | --- | --- |
| 1.00 | 545 | 29 | 0.053 | 8.19 |
| 1.50 | 249 | 16 | 0.064 | 4.52 |
| 2.00 | 128 | 10 | 0.078 | 2.83 |
| 3.00 | 51 | 3 | **0.059** | 0.85 |

Neither column is readable across those rows. `report["stretch"]` fixes the denominator at the link
set the mesh had at stretch 1.0, recovered exactly rather than re-drawn - the per-pair skew is stored
for the life of the mesh, so scaling the distance back reproduces the unstretched RSSI to the bit:

| stretch | links at 1.0 | still links | lost to the cliff | marginal now | total cost |
| --- | --- | --- | --- | --- | --- |
| 1.00 | 545 | 545 | 0 (0.000) | 182 (0.334) | 0.334 |
| 1.25 | 545 | 377 | 168 (0.308) | 158 (0.290) | 0.598 |
| 1.50 | 545 | 249 | 296 (0.543) | 104 (0.191) | 0.734 |
| 2.00 | 545 | 128 | 417 (0.765) | 59 (0.108) | 0.873 |
| 3.00 | 545 | 51 | 494 (0.906) | 16 (0.029) | 0.936 |

**`lost_to_cliff` dominates, and that is the finding, not an artefact.** This model degrades a link
until it reaches sensitivity and then deletes it, so most of what stretching costs is invisible to the
delivery curve. A third of links are already marginal at rest under the thermal floor (0.334 at
stretch 1.0). Letting sub-sensitivity pairs deliver probabilistically would move the balance from
`lost_to_cliff` toward `marginal_now`, and it is a change to the vendored physics.

### 5.8 Noise profiles: a floor that moves

`--noise-model` sets the static floor (§5.6). `--noise-profile` varies it in time. All three are
hashed from the seed rather than drawn from the RNG, so switching one on leaves every other draw in
the run exactly where it was - the arms of a noise sweep differ in the field and in nothing else - and
the field does not depend on the order the event loop happens to run in.

**`temporal`** is a smooth field with a coherence time τ, and a packet is judged on the **worst**
excursion its own airtime spans, not the mean. A frame is decoded as one unit: a single deep fade
anywhere inside it corrupts enough coded symbols to fail the frame. The length penalty that falls out
is superlinear, where the vendored curve's is a flat 0.8 dB per 100 bytes. At σ=3 dB, τ=500 ms, the
mean worst excursion a full payload meets:

| preset | airtime at 237 B | mean worst excursion |
| --- | --- | --- |
| `SHORT_TURBO` | 0.175 s | +0.27 dB |
| `LONG_FAST` | 3.62 s | +3.21 dB |
| `LONG_SLOW` | 20.98 s | +5.77 dB |

τ is the knob that controls this. Set it near a short packet's airtime and the length effect
disappears; measured over a 6 h run, τ=500 ms costs 7992 receptions to excursions and τ=30 s costs
3345, because at 30 s a packet sees a flat offset it is as likely to gain from as to lose to.

**`periodic`** is a regular emitter that **wipes out whatever is in flight when it fires** - not an
SNR penalty, a hard loss. The chance of being caught is `(airtime + pulse) / interval`, so it needs no
coefficient and it is the hardest length penalty of the three. At a 10 s interval and a 200 ms pulse:

| preset | airtime at 237 B | frames wiped |
| --- | --- | --- |
| `SHORT_TURBO` | 0.175 s | 3.7% |
| `SHORT_FAST` | 0.351 s | 5.3% |
| `LITE_FAST` | 2.22 s | 23.2% |
| `LONG_FAST` | 3.62 s | 37.4% |
| `LONG_MODERATE` | 11.67 s | **100%** |

A frame longer than the interval cannot dodge it. This is the measurement that decides whether a
preset is usable near an interferer at all, and it is why the slow presets are not a free choice.
Mesh-wide and perfectly regular: one emitter every receiver hears, with no jitter, because that is the
adversarial case - a mesh cannot average it away.

**`transient`** is episodic and spatial: a window of raised floor over part of the map. Nothing extra
is needed to make it bite the stretched links first, because a fixed dB excursion removes the least
margin first.

Transient excursions only ever raise the floor. A band quieter than nominal is the temporal
field's business - its excursion can fall below zero on its own, and `saved_by_quiet_band` counts
the packets that arrived because of it. **For lift, use ducting** (§5.9): a floor-only model can
improve a link that already exists but can never create one, because `neighbours` is thresholded
on static RSSI, and lift that does not extend the graph is not the interesting half.

**A raised floor can now take a link down, which it could not before.** Every threshold derived from
the floor is evaluated per frame against the receiver's own band: `_sensitivity_at` decides whether
the reception is attempted at all, `_cad_floor_at` decides whether the receiver hears the channel as
busy and whether an interferer counts against capture, and both are re-read for the ducted audience.
An excursion used to arrive only as an RSSI penalty inside the PER curve, so it could fail a packet
but never remove a link - the same asymmetry the vendored path had. Measured on a 25-node mesh at
σ=6 dB, **19 directed links differ in existence between two instants**, where none could before.
Two counters split the two mechanisms, and they are not interchangeable.
`lost_to_noise_excursion` is a **failed PER draw** the band caused - the packet was attempted and
did not decode, which a higher coding rate can sometimes rescue. `lost_to_noise_floor` is a
**threshold not cleared** - a static neighbour whose RSSI is under the floor it faces this frame, so
the packet is never attempted and no coding rate reaches it. Read both beside `lost_to_collision` on
any run with a profile; a run where the second dominates is range-limited *at that moment* rather
than contention-limited, and that is a different problem with a different fix. What is still true is the *direction*: the graph
never grows from the floor moving, because `neighbours` is built at the median and nothing is added
to it. A quiet band makes an existing link likelier; only a duct adds a pair.

### 5.9 Tropospheric ducting - `--duct-per-hour`

Episodes when links far beyond normal range come alive: over water, under a temperature inversion, on
a still evening, signal arrives 10-30 dB stronger than the path loss says it should. Kept separate
from the noise profiles because it is the propagation path improving, not the floor moving. It
**does** extend the link graph - a candidate set of sub-sensitivity pairs is built at construction
and filtered by the lift in force - which is why it is the only lift mechanism here.

**A duct is not a gift, and reading it as extra reach misses the result.** Over 12 h, 30 nodes:

| | receptions | collisions | ducted receptions | median node channel util | quietest node |
| --- | --- | --- | --- | --- | --- |
| no duct | 107063 | 34452 | 0 | 19.5% | 0.4% |
| 1/hour at 25 dB | 133036 | 40896 | 19985 | 30.4% | **16.0%** |
| 2/hour at 30 dB | 343407 | 56609 | 231177 | | |

Receptions rise 24% and collisions rise 19% with them. The quietest node in the mesh goes from 0.4%
to 16.0% channel utilisation - it now hears the whole mesh, and the congestion machinery is being fed
a node count that is not really there. Interferers carry the same lift, so the extra audience contends
and collides rather than arriving into a channel that has gone magically quiet.

The interesting result is what happens **after**. A duct is learned: NodeDB entries, relay bytes and
`next_hop` records written through links that exist for half an hour and then do not. Read
`ducted_receptions` beside `lost_to_collision`, and `next_hop` staleness after the episode closes.

One lift figure for the whole mesh, which is the simplification - a real duct has a geometry and
favours paths along it, usually over water.

### 5.10 Batumi: what the only real snapshot is, and what it must not be asked

`--scenario batumi` is the one real mesh in the tree, and every geometry-dependent result rests on
it. Four facts decide what a Batumi run can be quoted for. All are read straight from
`presets/batumi.yaml`.

| | |
| --- | --- |
| **92 nodes, 55 unique coordinates** | 43 of them share a position with another; the three largest stacks hold 14, 13 and 10. Stacked nodes are separated by `path_loss_distance_floor_m: 780` and the fitted model, not by their geometry |
| **4 routers** | `--place routers` and `--place beside-router` cap here, and `alternate-routers` at 2. Above the cap a `--servers` sweep silently repeats the capped row - read `servers_placed`, never the requested count |
| **296 observed links, longest 23.2 km** | The fitted budget's envelope. Its ground-elevation terms are positive and unbounded against a log-distance penalty, so past the observed range two hilltop nodes gain more from elevation than distance takes away and the fit invents a link. `pairs_beyond_calibration` counts what fell back to the raw budget |
| **Its own roles, hop limits and node count** | The snapshot supplies them, so `--nodes`, `--role-mix`, `--router-fraction`, `--role-placement`, `--hop-spread`, `--hop-limit` and `--hop-assign` are **inert here** unless released by `--unlock-scenario`, and `--stretch` is refused outright |

**What is locked, and taking it back.** The snapshot's roles, mute flags and per-node hop limits
outrank the command line, so an arm over them reproduces the baseline cell for cell rather than
failing - a swept `--role-mix` on Batumi is a column of identical rows. `report["ground"]["locks"]`
names what this place decides for itself, on every run. `--unlock-scenario roles`, `hop-limits` or
`all` releases those attributes to the flags, and what was released is recorded in
`report["ground"]["unlocked"]` and printed on the run's own scenario line as `UNLOCKED roles`. Read
an unlocked cell as a counterfactual on Batumi's geometry and never as Batumi: its roles are no
longer the ones the mesh has. The lock is also why the scenario line reads `hop recorded` rather
than `hop spread 3-7` on a locked run - the spread the flag asked for is not what ran.

`--mirror` tiles it into reflected copies to ask what a bigger mesh of the same place does. Every
seam-spanning pair is outside the calibration envelope by construction, so at `--mirror 4` most of
the geometry is answered by the raw budget rather than the fit; read `pairs_beyond_calibration`
before reading anything else in a mirrored run.

There is no better real data available: every branch of the upstream repository carries this same
file. The live-map path (`--scenario map --bbox`) is the route to more.

---

---

### 5.11 Archive placement - `--place`

| Value               | Where the archives go                                                   |
| ------------------- | ----------------------------------------------------------------------- |
| `spread`            | farthest-point across the area                                          |
| `routers`           | on the highest-degree routers                                           |
| `alternate-routers` | every other router by degree                                            |
| `beside-router`     | a plain client one hop from each router                                 |
| `random-clients`    | ordinary nodes at random - the control for every deliberate arrangement |
| `hops-apart`        | targeting `--hops-apart` pairwise separation                            |
| `every-nth`         | every `--place-stride`-th node along the mesh's principal axis, ends included - the arrangement a line or a corridor asks for and the one `spread` cannot make |

**Known limitation:** `hops-apart` picks greedily from a high-degree start, which on a `chain` walks
only a short way along it. On a 24 km chain with 8 archives it clusters them in the left third and
strands 25 of 112 nodes with no archive in reach. A chain-aware placement that spreads along the
principal axis does not exist yet, and testing sync quality on such a mesh would measure the placement
instead.

### 5.12 uk-mesh-region topology files - `--topology-file`

Two generators write the files `--topology-file` reads. Inputs and outputs stay under
`~/mesh-corpus/uk-mesh-region/` (local only, anonymised indices).

| Generator | Link table | Use |
| --- | --- | --- |
| `sfpp.topology_real` (cal1-cal3) | measured links verbatim; recorded hops and modelled pairs (P ≥ 0.5 within 40 km) drawn from a distance-only fit | earlier campaigns; its fit has n ≈ 0.7, not a physical slope (MODEL §3, "The uk-mesh-region pair fit") |
| `sfpp.pairfit3` (cal4c) | every pair decided from observation, the model filling only nodes outside the fit; no draws | **the rollout file** for runs on the uk-mesh-region geometry from 2026-11-27 |

```bash
PY=.venv/bin/python; R=~/Meshtasticatom-sim-results/radio-fit
# 1. the pair table: every relaying pair, labelled, with knife-edge tables (about 20 s)
$PY -c "import numpy as np; from sfpp import pairfit as P; np.savez_compressed('$R/pairs.npz', **P.load_pairs(P.Dem()))"
# 2. a planted test on the real geometry: run several seeds before trusting a real fit
$PY -m sfpp.pairfit3 --pairs $R/pairs.npz --calib <site-term-only fit .npz> --synthetic 1 --out $R/syn-s1.json
# 3. the real fit, with node-held-out folds (about 6 min)
$PY -m sfpp.pairfit3 --pairs $R/pairs.npz --real --out $R/fit.json
# 4. the topology file; refuses an existing path
$PY -m sfpp.pairfit3 --pairs $R/pairs.npz --out $R/fit.json --fit-npz $R/fit.npz \
    --write-topology ~/mesh-corpus/uk-mesh-region/derived/topology-ne-narrow-slow-cal4c.json
```

scipy and jax are needed for the fit only (`sfpp/requirements.txt`). The file's `radio_model` block
carries the fit, its fold results and the gate. Name it in a result by content: TRAPS 26.

**The observed-link file.** `python -m sfpp.observed_topology` writes the uk-mesh-region with only pairs
that carry evidence, cross-checked against the raw link and multi-hop files, and records its
sources by content. By default it keeps the pairs cal4c labelled `measured` or `recorded`.
`--from-raw` ignores those labels instead: the measured links are the raw observer records with
their own SNR (less the coding correction), the recorded links are the raw multi-hop segments
matched by position with `topology_real`'s count floor and long-hop rule, and a recorded-only pair
takes `--recorded-snr-db` (default 0.0, written as `snr_source: "default"`). `--summary` prints the
counts, components and cross-check; a file is written once and never overwritten.
`--largest-component` keeps only the largest connected component and records the dropped nodes
under `observed.unlinked_nodes` as observed-but-unlinked, each with `source_index`, coordinates,
role and archive flag. `source_index` is the pre-filter step-1 index (the same space as
`observed.omitted_nodes`), not the new node index and not the v2 observed index: on the real world
the island is 13/138 there and 9/106 in the v2 file. The cut world carries schema
`sfpp-topology-v3`; a campaign is keyed on the topology file's identity, so a v3 file is never
pooled with the v2 baseline.

**Schemas and the v4 fields.** The loader accepts `sfpp-topology-v2`, `-v3` and `-v4`, and refuses
any other schema or a file with no schema. v4 keeps the v3 fields and adds, all optional:
`ignore_relays` on a node (node indices whose transmitted relay byte it drops), `snr_sd` per
directed link (used instead of range/4 when present), `samples_ignored` per link, and `foreign` on
a node (frames/hour, airtime share, median RSSI). A v3 file with no `snr_sd` still uses the range/4
fallback. `ignore_relays` is matched by the same transmitted byte the firmware compares, so two
nodes sharing a byte collide. Foreign figures are recorded as `report["ground"]["foreign_load"]`
with a named gap; the transport has no background-occupancy input to apply them to.

**The text replay.** `--replay-texts` reads a CSV built by `python -m sfpp.replay_schedule` from a
siphon database. A siphon row is one reception by its radio, not one text: a text heard again
through another relay a few seconds later is a second row with the same sender and packet id, and
the default replay sends it as a second text. In the standard replay, the busiest 24 h by
receptions, 1,057 rows are 551 distinct texts (497 heard twice, 4 more than twice, 50 once), the
repeats arriving a median 2.4 s after the first (p90 6.6 s). `--unique` drops the repeats, picks the
busiest 24 h by distinct texts (857) and writes `eastcoast-mesh-replay-*-unique.csv` beside the standard
files, which it leaves alone; the same senders map to the same nodes. `--window START_MS,END_MS`
replays a named window instead, for example the standard replay's day without its repeats (551
texts). `--topology-file` (the observed world's file) maps senders and folded recipients onto that
file's `observed.largest_component_nodes` instead of `0..N-1`, so no text is originated on a node
the world leaves isolated; the report carries `world_nodes`, `component_size`, `components` and
`component_nodes`, and a T2 result's `replay` block carries the same beside `mapped_nodes` and
`mapped_outside_component`. With `--topology-file`, the builder also writes a
`.meta.json` beside each schedule naming the topology's path, size and sha256; a v3 world requires
that metadata and refuses a schedule without it, because a stale v2 schedule's indices can all fall
inside the cut world while naming different nodes.

## 6. Presets change reception, not just airtime

Same 60 nodes, same positions, only `--preset` changed:

| Preset           | Sensitivity | Links | Degree | Diameter       | Isolated | Airtime (53 B) |
| ---------------- | ----------- | ----- | ------ | -------------- | -------- | -------------- |
| `SHORT_FAST`     | −121.5      | 105   | 3.5    | **fragmented** | **3**    | 111 ms         |
| `MEDIUM_FAST`    | −126.5      | 160   | 5.3    | 10             | 1        | 353 ms         |
| `LONG_FAST`      | −131.5      | 259   | 8.7    | 7              | 0        | 1190 ms        |
| `LONG_MODERATE`  | −134.5      | 355   | 11.8   | 5              | 0        | 3609 ms        |
| `LONG_SLOW`      | −137.0      | 449   | 15.0   | 5              | 0        | 6431 ms        |
| `VERY_LONG_SLOW` | −140.0      | 576   | 19.2   | 4              | 0        | 11289 ms       |

Preset feeds four paths: **sensitivity → the link graph** (18.5 dB across the range, so 105 links
against 576 on identical geometry - the dominant effect), airtime → contention → collisions, coding
rate → PER, and SF/bandwidth → CSMA slot time. A preset change is a different _mesh_, not just a
different clock. At `SHORT_FAST` this geometry does not stay connected at all, which is why the
diameter column reads fragmented rather than a number.

---

## 7. Outputs

### 7.1 The JSON report

| Section        | Contains                                                                                                                                                                                                              |
| -------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `mesh`         | nodes, area, degree, `diameter` (`None` if fragmented), components, routers, topology                                                                                                                                 |
| `traffic`      | the largest section, and the one that grows. Includes **`cancelled_by_weaker_relay`** and **`cancelled_reach_lost`** - duplicate suppression backfiring, where the relay heard by fewer nodes silences the one heard by more. Offered load and airtime (originated per class, **`channel_utilisation`** and **`node_channel_util_percent`** - two different things, see below - transmissions, **`queue_drops`**, `dropped_to_backoff_cap`, receptions, collision, half-duplex and PHY losses, congestion coefficient), then one family per mechanism: next-hop routing (`next_hop_*`, `route_expired_*`, `routes_lost_to_eviction`), the NodeDB tiers (`nodedb_evictions`, `warm_*`, `dm_blocked_no_key`), signing (`packets_signed`, `dropped_unsigned_strict`, `dropped_unverifiable`, `dropped_downgrade`, `signature_bootstraps`), traceroute (`traceroutes_sent`, `traceroute_routes_learned`, `traceroute_uncorroborated`, `route_cache_*`), hop scaling (`hop_samples`, `hop_rolls`, `hop_limit_lowered`), and the unreleased mechanisms (`extra_repeats_*`, `early_floods`) |
| `by_class`     | per portnum: sent, received, **per-node reception distribution**, `nodes_receiving_none`, airtime share, `archived`, and on a mesh of 256 nodes or fewer **`per_node`** - the vector the distribution was taken from, one share per node, in this run's own node order. Six statistics cannot show *which* node is deaf or that two classes fail at the same one; the retired explorer drew it as a dot per node per class when the digest carried it                                                                                                   |
| `by_hop_limit` | reception and hops traversed, split by the node's own limit                                                                                                                                                           |
| `baseline`     | text reach min/median/mean/max, the same reach split by **how it arrived** (`text_on_air_*` and `text_overheard_*` - see §7.3), routing ceiling, and the loss split into beyond-hop-limit against lost-within-reach |
| `designated`   | the archive-sited nodes' own reception, with the archive off or on, plus held and the reconciled gain                                                                                                                 |
| `observers`    | per-observer direct against overheard, and replay placement error                                                                                                                                                     |
| `sfpp`         | held, union, adverts, objects moved, bytes and airtime by message type, decode failures, misdecodes, escalations, bystander pickups, **`silent_losses`**, the at-rest audit, drift telemetry, and the stretch metrics |
| `client`       | R1 requests, recovered texts, p50/p90 latency, request/reply bytes, and the one-outage assumption |
| `admin`        | per hop of separation, and **per session rather than per request** - a change that took on the third press is a change that took: `sessions`, `requests_sent`, `attempts_per_session`, `request_delivered`, `session_completed`, `success_rate`, `completed_on_attempt` (everything in `1` means the retries are dead weight), and **`failed_because`** splitting `request_lost` / `reply_lost`, counted once per failed session on its final attempt. Present only with `--admin-probes-per-hour` |
| `dm`           | direct messages, judged **at the node addressed** - `composed`, `delivered`, `reception`, `lost`, plus `no_key` and `no_addressable_peer` (nobody in the node list yet) and `reception_of_attempted` over all three outcomes. `hops` and `latency_ms` distributions at the recipient, and the population - `eligible_nodes` / `originating_nodes` / `emitting_nodes`. Present only with `--dm-per-hour` |
| `models`       | the resolved model stack, by name: `path_loss` (`--path-loss-model`), `noise` (`--noise-model`), `payload_loss` (the PER curve's own name, null when off), and `link_calibration` / `capture_collision` / `asymmetric_links`. Every one of these has a weaker default, and a run that does not name them cannot be compared with one measured under different physics |
| `proposals`    | behaviour **no release ships**, engaged on this run. Empty on an unmodified profile. `sfpp/mesh.py` `PROPOSALS` is the declared set and states why each is one; a non-empty list also prints a banner before the summary, because a proposal read as firmware is the misreading this exists to prevent |
| `link_quality` | every directed link graded by margin over sensitivity: `comfortable` (≥10 dB), `adequate` (5-10), **`fragile`** (<5, so a little fading removes it), plus **`one_way_links`** (heard one way only - the amplifier signature) and `near_miss` (pairs within 6 dB *below* sensitivity, i.e. what the cliff hides) |
| `hops_away`    | how far away each node's NodeDB believes its peers are, against the topology's own answer - the belief and the truth side by side. **`typical_nodes`** is the readable few: see §7.2 |
| `hop_scaling`  | the firmware's hop histogram: truth, what a node observed, and what its estimator inferred per hop, plus the recommendation it would make                                                                            |
| `adaptive`     | the per-node time series `--trace-interval-s` collects. Empty unless that flag is set                                                                                                                                |
| `opts`         | every resolved option, so a report can be replayed without the command line that made it                                                                                                                            |

`seed`, `label`, `transport` (the commit that produced the run) and `wall_seconds` sit at the top
level beside these.

**Two utilisation figures, and they answer different questions.** Confusing them overstates
congestion badly, because spatial reuse means most transmissions never overlap at any one receiver.

| Field | Is | Range |
| --- | --- | --- |
| `channel_utilisation` | every node's transmit time summed, over elapsed time - **aggregate demand**, not a busy fraction. 1.0 is one channel-second asked for per second | unbounded; above 1 is normal on a mesh with spatial reuse |
| `node_channel_util_percent` | `AirTime::channelUtilizationPercent` per node, as a distribution: six ten-second buckets charging every packet the node could hear above the CAD floor, decoded or not, plus its own transmissions. **What a real device reports, and what sizes its contention window** | 0-100 |

On one 60-node 8 km mesh the two read 1.9x and a 25% median respectively. Quote the second when
asking whether a mesh is busy; quote the first when asking what a change did to total airtime.
Sampled on a cadence during the run, because the ring covers sixty seconds and a single read after
the last packet returns zero.

**Stretch metrics** - the ones that answer "was this worth it on a wide mesh":

- `structurally_unreachable` - no path within the _sender's_ hop limit exists, so nothing would ever
  have delivered it
- `recoverable_from_reachable_archive` - unreachable, but held by an archive the node can reach
- `delivered_though_unreachable` - **unreachable and the node has it anyway.** Proof of
  archive-delivered coverage, not an inference from what a server holds
- `per_node_share_of_unreachable_delivered` and `nodes_with_zero_delivered` - the tail, because the
  mean is dragged up by nodes that had little to recover

### 7.2 The few nodes the hop histograms are printed for - `hops_away.typical_nodes`

`hops_away` carries a histogram per node, which at 60 to 500 nodes is why nobody reads it.
`typical_nodes` picks five and labels each with what it stands for, ranked by **observed reach**:
`worst`, `p10`, `median`, `p90`, `best`, each carrying `of_nodes` so one node is never mistaken for a
population. Two labels landing on the same node on a small mesh are merged rather than printed twice.

**Not the mean node**, deliberately. §7.4's standing instruction is to prefer the worst node to the
mean, and the node every archive argument is about is the one whose receptions stop above two hops
while the topology offered six.

Each row carries **three histograms, two of which are in different units** - which is easy to misread,
so the unit is in the key:

| Key | Counts | Comparable with |
| --- | --- | --- |
| `truth_peers_at_hop` | **nodes** at each hop distance, from the topology | `estimated_peers_at_hop` |
| `estimated_peers_at_hop` | **nodes** the firmware module believes sit at each hop - its own *scaled* histogram (counts over its `filtering_denominator`, which is the array the recommendation walk reads), averaged over the run | `truth_peers_at_hop` |
| `observed_receptions_at_hop` | **receptions** that arrived having travelled that many hops | neither of the above |

The first two are belief against truth in the same unit, which is the comparison the hop
recommendation rests on. The third is a different quantity - one busy neighbour contributes many
receptions at one hop - and must not be read as a third column of the same table.

`truth` has no zero bucket and `observed` does. That is not a discrepancy: a node is not its own peer,
but a direct reception has travelled no hops.

**The estimate is averaged over the run, not the last value** - a converged estimator and an
oscillating one have the same final reading. It needs `--reception-bin-s` to have something to average
and is `null` without it, rather than a snapshot wearing the name. Each row also carries the state the
recommendation came from - `suggested_hop`, `table_fill_percent`, `filtering_denominator`,
`dropped_full` - because a suggestion off a full table with a raised denominator is a different claim
from the same number off a table with room in it.

Mesh-wide aggregates of the same three quantities are in `hop_scaling`, which is the section to read
for a trend and this one for a node.

### 7.3 What counts as success

Four questions, four denominators. **They are not comparable to each other**, and the commonest
misreading of this tool is treating one as a proxy for another. Each is a primary line on the text
report.

| Metric | The question | Denominator |
| --- | --- | --- |
| `baseline.text_reception_mean` | of all nodes, what share **hold** a broadcast, by any route? | every node, every broadcast |
| `baseline.text_on_air_mean` | of those, what share the **broadcast itself** delivered - first chance | every node, every broadcast |
| `dm.reception` | did the DM reach **the one node it was addressed to**? | DMs that reached the air |
| `admin.<hops>.success_rate` | did the operator's change take, within the attempts they made? | sessions the operator wanted |
| `sfpp.held_fraction_mean` | what does an archive **hold**? | objects originated |

A worked example, one 3 h Batumi run: text reach 0.873, DM success 0.966, admin 0.760 at one hop,
archive held 0.933. The DM figure being higher than the broadcast figure does **not** mean DMs work
better - a DM needs to reach one node and gets acknowledgements and retries, while text reach is the
fraction of *all* nodes that heard it. Different denominators, not a comparison.

**Text reach is two delivery paths, and only one of them is the mesh.** `text_reception_mean` counts
a text a node holds however it got there, and an archive replaying an object files it into the same
set through the replay header (`campaign._file_bystander`). So a protocol that puts replays on
the air raises that number without the broadcast reaching one node more, and it did: on a 20-node
line at 3 hops, `--protocol sr` reads 0.4111 against the archive-off control's 0.3264 while its
per-node broadcast reach is identical to the control **at every node** - the whole difference is the
bystander pickup rate, to four decimals. `text_on_air_mean` is the first-chance half, `text_overheard_mean`
the replayed half, and they sum to the total. The per-node vectors in `by_class.text.per_node` are
the on-air half; `per_node_overheard` sits beside them rather than inside them.

**Quote `text_on_air` when asking whether the mesh got better, and `text` when asking what a user
ends up holding.** The digest carries all three, and `collate.COST` is `text_on_air`
draws the split two ways: the per-node scatter extends each node's dot by the reach its replays
added, and `text delivery: on air vs overheard` is the stacked bar per cell.

**Each question separates its own failure modes**, which is the part a single rate cannot do:

- **Broadcast** splits reachability from loss. `reach_ceiling_mean` is what was reachable at all,
  `missed_beyond_hop_limit` is what no hop limit could have carried, `missed_within_reach` is what
  was reachable and lost anyway. The example run reads 1.000 / 0.000 / 0.127 - everything was
  reachable, nothing died to the hop limit, and all the loss was contention. That triple answers
  "would more hops help", which the mean alone cannot.
- **DM** splits `delivered` from `no_key` (never composed - the sender holds no key for the peer) and
  `no_addressable_peer` (the sender's node list was empty, which is the state a fresh node is in
  before nodeinfo spreads). Only the first is a mesh failure; the other two never reached the air.
- **Admin** splits `request_lost` from `reply_lost`, so an asymmetric session failure is visible. In
  the example run, 1 hop failed 4 outbound against 2 return - the request leg is the weaker one, and
  a rate alone would have hidden which. `attempts_per_session` says what the successes cost.

**The safety gate must read zero.** `sfpp.silent_losses` is the design-falsifying counter, and the
text report prints `← STOP, this falsifies the design` beside it if it is not. Read it with
`audit_checksum_agrees_sets_differ` (the at-rest audit disagreeing with the checksum), `misdecodes`
and `decode_failures`. A run with a good reception figure and a non-zero silent-loss count is not a
good run.

**Loss attribution counters are opportunities, not rates.** `lost_to_collision`,
`lost_to_phy`, `lost_to_half_duplex`, `lost_to_noise_excursion`, `lost_to_noise_floor`,
`queue_drops`, `hops_exhausted`,
`next_hop_unresolved`, `reliable_failures` all count **per reception opportunity**: one broadcast
heard by fifty nodes can produce fifty collision losses. The example run shows 207,917 collision
losses alongside a healthy 0.873 reach, and that is not a contradiction. What the counters are good
for is the *ratio* between them - `lost_to_collision` far exceeding `lost_to_phy` says the mesh is
contention-limited rather than range-limited, which is a different problem with a different fix.

**One metric here is not user-facing success.** `held` and `union` are what an archive *has*. There
is no client hydration path, so nothing measures a user asking a server for what they missed; the
only measured end-user gain from the archive is bystander pickup. Every other metric on this page is
a delivery measurement. That one is inventory.

### 7.4 Reading it

Every per-node quantity is `min / p10 / median / mean / p90 / max`. **Prefer the worst node to the
mean**: on a stretched mesh the result is bimodal - nodes near an archive gain a great deal, nodes past
the last archive gain nothing - and a mean describes neither.

### 7.5 The report and the charts

Both are written by the run itself, into `reports/` and `figures/` beside the JSON, so an unattended
run leaves a complete result and no post-processing step to forget. `--no-charts` skips only the
charts; the JSON and the text report are written either way.

The report is the per-portnum statistics with the archived class marked and listed first, then the
four delivery figures of §7.3 as primary lines - text reach, the routing ceiling and its loss split,
DM success with its failure split and recipient-side hops and latency, and admin success per hop of
separation with `failed_because` and what the successes cost in attempts - followed by what only an
archive could have delivered, and the `silent_losses` gate. The two utilisation distributions get a
line each, because they answer different questions over different windows.
The charts are per-class reception spread with the worst node marked, airtime by class, and the
stretch metrics where present - each footered with the transport commit, seed and duration, so a
figure cannot be read against the wrong code.

---

### 7.6 Reception over time - `--reception-bin-s`

Every other delivery figure in the report is a whole-run total, and a total cannot tell a mesh that
delivered steadily from one that delivered well for a day and then stopped. The sweeps run 72
simulated hours so that three diurnal cycles are in the data - and a cycle is only readable if
something samples inside it.

`--reception-bin-s 3600` fills `report["series"]` with one row per hour: per class the `originated`
and `receptions` counts and the `rate` between them, plus `hour_of_day` so a diurnal shape can be read
without working out where `--start-hour` put the run. Beside it, `load` carries the per-bin difference
of the mesh counters - transmissions, receptions, `lost_to_collision`, `lost_to_phy`, `queue_drops`,
airtime - and the channel-utilisation distribution sampled at that moment.

Measured on a 72 h, 40-node, `--diurnal commuter` run: text originations run 34/hour at 08:00 down to
2-3/hour at 02:00-04:00, and `lost_to_collision` tracks it from 5456 to 1444. That is the 17:1 curve
§4.4 describes, visible rather than averaged away.

**Three things to know before quoting a row.**

- **Read `rate` against its own `originated`, never across bins alone.** Traffic is not flat, so a
  quiet bin has a noisy rate: the 03:00 bin above reads 0.88 on three packets. The denominator is in
  every row for exactly this reason.
- **Bins are cut by *reception* time, not origination.** Over a bin far wider than the latency - an
  hour against seconds - the two agree except for packets straddling a boundary. **The first and last
  bins are the ones to distrust.** Tracking an origin time per packet would mean a slot on `Packet`
  and a live dict of every id in the run, which is not worth it for an edge effect two bins wide.
- **`rate` is the same quantity as `by_class.reception_rate`**, partitioned by time rather than
  recomputed - so a row and the whole-run figure can be read against each other.

**The chart is the form to read it in.** A run with a series renders `<name>-series.svg` beside the
JSON - two panels sharing an x axis, because they answer different questions and the pair is the
answer: reception rate per class, and channel utilisation with collisions over the same bins. A
reception dip during a utilisation peak is congestion; the same dip in a quiet hour is not. **22:00 to
06:00 is shaded**, which is what tells "the mesh got quieter" from "it was 4am". Gaps are not bridged -
a bin with no denominator has no rate, and a line through it would be a trend through an hour with no
measurement in it. Collisions share the percentage axis scaled to their own peak, and the legend
carries that peak so the line cannot be read as a percentage.

The load counters are sampled on a timer, not counted per event: the loss counters are per reception
*opportunity*, so one broadcast heard by fifty nodes produces fifty of them, and incrementing a
per-bin structure on each would put a dict write in the busiest path in the simulator to produce a
number that is a subtraction of two totals. Channel utilisation is sampled rather than differenced
because it is a percentage at a moment - and sampled *during* the run because `AirTime`'s ring covers
sixty seconds, so a single read at the end returns zero.

### 7.7 The mesh map - `--mesh-map`

An SVG of the mesh a run actually had, written beside the JSON. Hand-written, no plotting dependency,
so it works wherever the simulator does. `diagram.py` does not replace it and is not replaced by it:
that one builds a synthetic topology to check what a placement does to a shape, this one draws the
real thing, which needs four things the other has no concept of.

| It shows | Because |
| --- | --- |
| **Role** as the mark, ordered by how much the node relays - filled square ROUTER, hollow square ROUTER_LATE, diamond CLIENT_BASE, dot CLIENT, hollow dot CLIENT_MUTE | A role is a rule about relaying, so that is what the shapes should order by. Only the roles the mesh actually has reach the legend, each with its count |
| **An archive as a ring around the role mark**, not instead of it | An archive on a router and an archive on a muted client are different deployments. A map drawing both as one red dot cannot say which you are looking at |
| **The `--protocol none` control as a dashed ring** | Same nodes, same places, no archive. The control has to be visible as a control |
| **Fragile links in red**, over every other link faint | Two passes, because one is unreadable: 2000 links at equal weight is a grey rectangle, and drawing only the weak ones loses the shape. `fragile` is the same under-5 dB margin `link_quality` uses, so the map and the report agree on the word |
| **One scale for both axes** | A corridor or a chain scaled per-axis is a picture of a different shape, and shape is the whole point |

**The one deliberate lie, and the map says so on its face.** Co-located nodes are fanned out onto a
small circle around their true position, so they can be seen and their roles read. On Batumi that is
43 of 92 nodes (§5.10); plotted literally it is 92 nodes drawn as 55 dots with a third of the mesh
invisible. The footer names the count that was moved. A count badge on one dot would have been honest
about position and useless about roles, which is most of what the map is for.

`report["mesh_map"]` records what the picture claims - nodes, links drawn, fragile drawn, links
skipped past the cap, the role histogram, stacked count and extent - so a figure can be checked
against the run rather than trusted because it looks like a mesh.

**The same map as data, so a page can draw it.** Alongside the claim, `--mesh-map` records the mesh
as points and links, which the retired rolling page rendered (§7.8). One Batumi map is **16.5 kB of
JSON against a 205 kB SVG**, and it is split in two because the two halves change independently:

| Half | Holds | Changes when |
| --- | --- | --- |
| `geometry` | node positions, every link with its margin in whole dB, the extent, preset and sensitivity | the radio does - power, propagation, siting, node count |
| `overlay` | the role of each node, which hold archives, which are designated | only what the nodes *do* - unlocking roles rewrites every mark without moving a link |

Positions are stored in decametres from the extent's corner: at 900 px across 20 km one pixel is
some 25 m, so 10 m is already below the ink and metres would double the payload for nothing. Margins
are whole dB, because the picture only buckets them. Links are capped at `MAX_STORED_LINKS` (6000)
with the dropped count recorded, which on any real snapshot never bites.

The split is what makes it cheap: across one 72 h Batumi batch, **102 of 123 cells shared a single
geometry**, and `collate --maps` enters each one once under the hash of its own contents, so the
page carries 17 geometries rather than 123 maps.

**The data needs no `--out`; the SVG still does.** `sweep.py`, `matrix.py` and `design.py` write
their own JSON and pass no `--out`, so no `.svg` file appears inside any of the three - but the
points and links reach the report wherever `--mesh-map` is set, which is what the digest and the
page read. The file, when there is one, is named by seed, so one `--out` directory holds one map per
seed. Asking for a map cannot move a number: `test_series.fingerprint` drops `mesh_map` from the
report it hashes for exactly that reason.

### 7.7a How a block is named

A block name is three things at once: the **row identity** the retired rolling page tracked across runs, a
**path component** (`figures/<block>.svg`, `reports/<block>.txt`, `<block>.json`), and a label a
reader has to place at a glance.

A name carries its domain: **`<DD>-<subject>[-<qualifier>]`**, two-letter uppercase domain and a
lowercase kebab tail. Lowercase tails make two names that differ only in case impossible, which is
the one collision `collate.safe_name` cannot resolve for itself; and no name may hold a double dash,
because the retired explorer read `<block>--<label>.svg` as a block's extra figure. `sweep.LEGACY_BLOCKS`
is the by-name exemption list and is **empty**: every block matches the grammar.

The names were once round letters - the order the questions were asked - so `F` held the degradation
blocks and, much later, the future-radio ones, and `R` held twenty-nine unrelated things. All 87
were migrated to the scheme below, and the trend rows on the results branch were rewritten with
them, so no history was stranded. The round letters appear only in `TRAPS.md`, which describes bugs
found while they were still the names.

| Domain | Holds | Blocks |
| --- | --- | --- |
| `BL` | baseline and paired controls: the shipped default on a given mesh | `BL-control` |
| `MS` | mesh composition and scale: count, density, area, topology, mirroring, siting, **roles** | `MS-density`, `MS-hopscale`, `MS-oversubscribed`, `MS-roles`, `MS-roles-fav`, `MS-router-late`, `MS-siting`, `MS-size`, `MS-stretch`, `MS-topology` |
| `RF` | radio and propagation: path loss, noise, ducting, calibration, presets, power, gain | `RF-bw500`, `RF-duct`, `RF-eu-presets`, `RF-noise`, `RF-preset`, `RF-preset-turbo`, `RF-pulse`, `RF-stretch-duct`, `RF-txpower` |
| `RT` | routing and reach: hop limits and their assignment, adoption, rebroadcast | `RT-adopt`, `RT-favourites`, `RT-hopassign`, `RT-hoplimit`, `RT-hopspread`, `RT-rebroadcast`, `RT-spread` |
| `DM` | how an addressed message **behaves**: escalation, transport, acknowledgement | `DM-mode` |
| `TH` | **throttles**: what the firmware does to offered load - interval scaling, reach target, per-class multipliers | `TH-congestion`, `TH-congestion-input`, `TH-congestion-mode` |
| `DB` | the node database: hot store cap, warm tier, and the board mix that sizes them | `DB-hotstore`, `DB-hotstore-stress`, `DB-platform`, `DB-warm` |
| `LD` | offered load: what the application asks for before any throttle acts on it, broadcast and addressed alike - intervals, diurnal shape, DM and traceroute and admin rates | `LD-chatty`, `LD-chatty-hops`, `LD-diurnal`, `LD-interval`, `LD-traceroute`, `LD-traceroute-small` |
| `FW` | firmware version mix: which release each node runs, and the proportion on an older one | `FW-firmware`, `FW-mixed`, `FW-mixed-26`, `FW-signing-cost`, `FW-versions` |
| `SC` | security policy: packet signing, and the admin and key rules that will join it | `SC-signing` |
| `DG` | imposed degradation: a failure applied, not a model | `DG-burst`, `DG-loss`, `DG-outage` |
| `AD` | adversarial meshes: removing what is known to help, one thing at a time | `AD-amplifiers`, `AD-amplify-worst`, `AD-badrouters`, `AD-flooding`, `AD-nomute`, `AD-siting`, `AD-worst` |
| `SF` | SF++ archive internals: how the sketch is tuned, not whether to have it | `SF-advert-transport`, `SF-bucket-mode`, `SF-bucket-time`, `SF-cadence`, `SF-capacity`, `SF-capacity-local`, `SF-capacity-window`, `SF-catchup`, `SF-hops-flat`, `SF-hops-spread`, `SF-jitter-global`, `SF-jitter-local`, `SF-place-flat`, `SF-place-spread`, `SF-provide-transport`, `SF-replay-order`, `SF-replay-order-broadcast`, `SF-resolve`, `SF-servers-allrouters`, `SF-servers-flat`, `SF-servers-spread`, `SF-signed`, `SF-sr-retries`, `SF-width`, `SF-window-size` |
| `PR` | proposals no release ships | `PR-crladder`, `PR-dmmode-cr`, `PR-protocol`, `PR-repeats`, `PR-repeats-busy` |

**A domain that needs the word "firmware" to describe itself, or that holds more than about a fifth
of the blocks, is a dumping ground.** That is what the letters became - `R` held twenty-nine
unrelated things - and it is why there is no `FW` domain for "firmware mechanisms": nearly everything
here is one. `FW` is the version mix and nothing else.

`SF` is the deliberate exception at 25 of 87. It is not a dumping ground by the test that matters:
every block in it varies one parameter of the same mechanism, and a reader looking for "how the
sketch is tuned" wants exactly that list. Splitting it would put `SF-capacity` and
`SF-capacity-window` in different domains, which is the opposite of what a domain is for.

**`PR-dm-telemetry` and `PR-dm-position`, specified.** A periodic class is broadcast today, so every
node that hears it learns from it and every relay pays for it. Addressed to one gateway, the packet
is carried toward that node instead. The firmware already takes the destination as a parameter -
`DeviceTelemetryModule::sendTelemetry(NodeNum dest)` sets `p->to = dest` and the periodic path passes
`NODENUM_BROADCAST` - so the proposal is a configuration change, not new packet machinery. Four
things have to be decided before it can be measured, and one of them is a trap:

- **Who addresses.** A share of the mesh (`--telemetry-gateway-fraction`) or only the `SENSOR` role,
  which in the firmware already means "emits telemetry, cannot be messaged" (`NodeDB.cpp:1532`) and
  is therefore the firmware-authentic population. This transport does not model `SENSOR` at all -
  `ROLE_HOP_FLOOR` names it and no role maps to it - so the role-scoped arm needs a new role in the
  census first, and the fraction arm does not.
- **Which node is the gateway.** It must be recorded, not implied: the highest-degree router-like
  node is the realistic default (it is usually the one with a backhaul), with an explicit index for
  a deliberate choice. A result that does not name the gateway cannot be compared with one that
  chose differently.
- **Still a channel message, not PKC.** The packet keeps the shared channel key and only sets `to`,
  so there is no key to acquire, no `MESHTASTIC_PKC_OVERHEAD` on the frame, and no PKI failure mode
  - and every node that overhears it can still decode it. That changes what the cost *is*: not "only
  the gateway learns" but "the mesh learns wherever the path happens to pass", which is a smaller
  loss than PKC addressing would be and has to be measured rather than assumed either way.
- **What the measure becomes.** Reach is the wrong measure for an addressed class: success is
  delivery *to the gateway*, and the cost is what the rest of the mesh no longer learns - which,
  being channel-encrypted, is the difference between who used to hear it and who still overhears it.
  Both belong in the report, because the trade is airtime against the mesh's own knowledge of itself:
  a node that never hears a sensor cannot show it on a map or route by its telemetry.
- **The trap.** An addressed packet with no learned route to the gateway floods anyway, so the
  airtime saving is zero while the single point of failure is real. The arm is therefore only
  readable crossed with `LD-traceroute` and next-hop learning, and the report has to state route
  availability. Measured without that, this produces a confident "addressed telemetry is free".

`DM` and `LD` split on **behaviour against volume**, not on broadcast against addressed. How a DM
escalates is `DM-escalation`; how many of them a node sends is `LD-dm-rate`, beside the broadcast
intervals and the admin rate, because all three are the load an application offers before any
throttle acts on it. So a row's prefix says whether the arm changed what the mesh was asked to carry
or what it does with it - which is the distinction a delivery number is read against.

`TH` against `LD` is the split worth defending. `LD-interval` is the interval an application asks
for; `TH-interval-pivot` is the node count above which the firmware overrides it. Three throttles
live there: the **interval** scaling (`congestionScalingCoefficient`, and its mode, input and pivot),
the **reach** target (`HopScalingModule`'s `TARGET_AFFECTED_NODES` - 40 by default, so 60 and 80 ask
what aiming a recommendation further costs), and the **per-class multipliers** on position and
telemetry. A fourth is declared and does nothing: `congestion_clamp` is in `FEATURE_TAG` and in every
2.8 profile, and no code reads it - so a run on `--profile 2.8` claims a clamp it never applies.

**`PR-<mechanism>-<variant>`**, so a pair reads as a pair rather than as two unrelated rows:

| Name | Is | State |
| --- | --- | --- |
| `PR-cr-ladder` | raise the coding rate on each retransmission (`coding_rate_ladder`) | modelled |
| `PR-cr-var` | coding rate chosen per link (`--coding-rate-var`) | modelled |
| `PR-power-var` | transmit power chosen per addressed packet (`--tx-power-var`); broadcasts are an opt-in arm | modelled |
| `PR-dm-earlyflood` | flood early on an unverified route (`early_flood_on_unverified`) | modelled |
| `PR-relay-repeats` | tolerate a second heard copy before cancelling (`extra_repeats`) | modelled |
| `PR-hop-lastrelay` | relay once with nothing left: `hop_limit` already 0, so the copy goes out at 0 and travels no further (`exhaust_hops`) | modelled |
| `PR-hop-eventcap` | cap what any relay passes on, so a long-range flood cannot eat a crowded event's channel (`event_relay_hop_limit`) | modelled |
| `PR-dm-telemetry` | telemetry addressed to a gateway node instead of broadcast: `p->to = dest` rather than `NODENUM_BROADCAST` | **reserved** - see below |
| `PR-dm-position` | the same for position | **reserved** - see below |
| `PR-sfpp-sr` / `PR-sfpp-chain` | whether the archive is worth having at all, against the baseline | modelled |

`SF-*` and `PR-sfpp-*` are deliberately apart: one tunes an archive that is switched on, the other
asks whether to have one. `PR-cr-ladder` and `PR-cr-var` are apart for the same reason - one raises
the coding rate on a retry, the other picks it per link, and reading either as the other is a result
about the wrong mechanism.

**A run's name is the same segments, chained.** A block is one arm; a run is the conditions it was
measured under, and those compose: `BL-batumi-AD-siting-local-PR-sfpp-sr` is the shipped baseline on
Batumi, with the adversarial siting arm, against the sketch. Read left to right as mesh, then what
was done to it, then what was proposed - the two-letter codes are a closed set, so a name splits on
`-` before any `[A-Z][A-Z]-` and each segment stands on its own.

| Rule | Why |
| --- | --- |
| Domain codes uppercase, everything else lowercase | the same reason a block name is: two names differing only in case are each valid and share one file on a case-insensitive filesystem, which is the one collision `safe_name` cannot resolve |
| Mesh segment first (`BL-batumi`, `MS-batumi-x4`) | it decides what every later segment means, and a run without one is a flat world |
| Proposal segments last | a reader wants "and what was proposed" at the end, and the proposals are what a run is usually filed under |
| One segment per axis, no repeats | a name that carries two `RF-` segments is two experiments, and its cells are not paired against one control |
| No segment omitted because it was the default | `BL-batumi` says the firmware is shipped-default; leaving it off makes an unlabelled run indistinguishable from an unfinished name |

The same string names the run directory, the digest's `run_id` and the files under it, so a page, a
report and a directory listing all say the same thing about the same run. `collate.safe_name` still
guards every one of those paths, but a name built to this grammar never needs rewriting.

### 7.8 The digest, and the retired rolling page

`collate.py` reduces a run to `summary.json` (the machine-readable digest) and `trend.md` (the page a
person opens). The retired `explorer.py` rolled every digest in the archive into one HTML page. Only the digests were
read, never the block JSONs, so the archive can drop the raw runs without losing its history.

**The page draws its charts, it does not carry them.** Every block panel renders from the digest
numbers embedded in the page itself, in the browser, from the same values as the tables beside them -
so a chart cannot disagree with its own table, and one exists wherever the page does. A figure
rendered beside a block JSON by `autochart.py` is shown as well, when `--figures` points at the
directory holding it; that is additional, because those figures live with the raw runs and the raw
runs are exactly what the archive is allowed to drop. With `--per-node` in the digest the panel also
offers **every node, by class**: one dot per node per packet class, which is where a single deaf node
or a class that fails alone becomes visible. With `--maps` it offers the **mesh map**, drawn from the
points and links of §7.7 rather than linked as an SVG that lives with the droppable raw runs.

**Fields are ticked, not selected one at a time.** Each panel carries a checkbox per field, because
the question a reader arrives with is nearly always comparative - did DM hold up where text did not -
and a control showing one metric at a time answers that only from memory of the previous click. Cells
become groups on the x axis with one bar per ticked field. The last set ticked becomes the default for
the next panel opened, since re-ticking the same three fields across fifty blocks is the whole cost of
the control.

**Fields of different units never share a y axis.** A selection mixing them draws one chart per unit
family - share, multiple, percent, count - each captioned with its own axis. This is the trap named
in `SHOWN` itself: `demand` has no ceiling and `chutil_p90` cannot pass 100, so one scale for both
ranks collapse instead of measuring it. Shares scale against 1.0 rather than the tallest bar, or 0.31
fills the panel and reads as success. A field the block has no number for is dropped rather than drawn
flat at zero - an absent measurement and a measured zero are different findings - and the caption
names what was drawn, not what was ticked.

Per block, beyond the metrics, the digest carries:

| Field | Is |
| --- | --- |
| `wall_seconds` | what this block's cells actually spent. Decides whether a job fits its `timeout-minutes` |
| `seconds_per_sim_hour` | the same, per **simulated** hour. **The only form comparable between two runs**, because the total moves whenever the seed count or `--hours` does. This is what the drift check gates on |
| `timing` | `{seconds_per_sim_hour, median, ratio, runs_compared}` against this block's own history, when `--history` is given and the block has at least two prior runs |
| `flags` / `fatal` | the warnings and failures, as sentences |
| `flag_kinds` / `fatal_kinds` | the same, counted by kind from `FLAG_KINDS`. Carried from the point each check fires rather than recovered by re-reading the sentence, so rewording a warning cannot silently un-group it |
| `explains` | what the cell covers, from whichever of the four surfaces declares it |
| `map` (per cell) + `maps` (per run) | **only with `--maps`**: the cell's `overlay` and a key into the run's `maps` registry, which holds each distinct `geometry` once. Deduplicated by content hash, so a scenario measured every night enters the archive once however many nights are in the window, and cells differing only in what the nodes do share one geometry. Taken from a single seed, for the same reason `per_node` is: node indices belong to one run |
| `per_node` / `per_node_seed` | **only with `--per-node`**: each class's per-node reach vector for that cell, and the seed whose node order it is. Off by default because this digest fed the retired rolling page, and one vector per class per cell is nothing for a single run and tens of megabytes across a season of scheduled ones. Never averaged across seeds - node 7 of one seed is a different node from node 7 of the next |

`--history <dir of run dirs>` turns on the runtime comparison. It is **warn-only in both directions**:
a hosted runner is shared hardware and a 30-40% swing between two identical runs is ordinary, so the
threshold is 2x; and a block that got *faster* by that much has not been optimised - a fragmented mesh,
an arm that stopped being read, or traffic that stopped being generated all cost less to simulate. This
is the check TRAPS.md #7 asks for and did not have.

The page has five tabs:

| Tab | Shows |
| --- | --- |
| **Trend** | which variables move a delivery measure at all, largest first |
| **Every block** | one panel per block, its cells across every run, with sparklines |
| **Schedule** | every declared cell against what the archive holds. **Two readings of "still to do" and they disagree by design**: the blocks sweep touches all 87 nightly, while the weekly surfaces touch a cell once a week, so *not in the latest run* means something for the first and nothing for the others. `never` is the column that means outstanding work. Cells in the archive that nothing declares - a renamed or retired cell - are named separately |
| **Run health** | per run: duration both ways, flags grouped by kind, blocks missing, and any block whose runtime drifted against its own history |
| **Runs** | one row per run, with a link to its `trend.md` |

The page stays a single self-contained file - no CDN, no fonts, no fetch - because it is served from a
git branch and has to work as a local file. The tabs are progressive enhancement: with JavaScript off
every panel stays visible and the page is one long document, which is also what printing and grepping
it want.

### 7.9 The `scorecard` section of a bench result

Every bench result (`python -m sfpp.bench`, and so every cell of `run-d1-arms.sh`) carries a
`scorecard` section, computed after the run from what the run recorded. It reads and changes
nothing. The denominators differ from the campaign report's, so read this first.

**Scored texts.** The texts the scenario composed, with the preloaded objects every archive starts
with left out. `archive_channels.<n>.live_text_share` and `held_share` divide by every composed
object including the preload; the shares below divide by the scored texts alone. A text that was
never composed (the sender was away) is not scored. `archives` are the nodes running the protocol,
or in a run with it off (`--baseline`) the nodes it would have run on, so an off run is scored on
the same nodes: its archives hold only what they heard on the air. `--preload-drop` is recorded
beside the section as `preload_drop` (the share) and `preload_dropped` (objects lost per archive);
the preloaded objects' repair is scored only in `history_repair`, never in `repair_lag`,
`archive_backlog` or the transmission counts.

| Field | Meaning |
| --- | --- |
| `scored_texts` | how many texts are scored |
| `archive_coverage` | per archive: `live_texts`/`live_share` heard on the air, `held_texts`/`held_share` in its store at the end, `own_texts` composed there, `offline_s` away; `live` and `held`: distribution over archives (n, min, p10, median, mean, p90, max, nearest rank); `ceiling`: share of scored texts held by at least one archive at the end, which no repair between archives can exceed; `in_no_archive`: the texts missing from the ceiling; `protocol_running` |
| `ordinary_coverage` | every node that is not an archive: `held_share_all`, `held_share_online_half` (nodes away for at most half the run) and `held_share_reachable` (nodes with a link path to some archive) as distributions of held scored texts over scored texts; `held_share_possible` (the same reachable nodes, each over its own possible set: the scored texts any archive it can reach holds at the end plus the texts it heard live) and `nodes_possible`; `nodes_holding_none`, `nodes_unreachable`, `nodes_filing_overheard`; `texts_by_path` (live, overheard, requested; **node-texts**, so never a headline); `overheard_lag_s` and `requested_lag_s`: seconds from some archive first holding a text to this node getting it that way; `texts`, `duration_s` and `per_node`: parallel lists `node`, `live`, `overheard`, `requested` (scored texts by path), `held` (all scored texts held), `offline_s`, `hops_to_archive` (None when no path), `possible` and `held_possible` (None when unreachable), `held_share_possible`, and `node_texts`: the same sums with `unit: "node-texts"`, out of `headline()` |
| `overhearing_bonus` | M14 in distinct texts, an upper bound: `texts_reached` (at least one ordinary node lacking the text filed it from an SF++ frame), `texts_reached_overheard` and `texts_reached_requested`; `nodes_per_text` as a distribution; `lag_s` (from the original send to the filing), and `overheard_lag_s` / `requested_lag_s`. Never netted against cost; `unit: "distinct-texts"` |
| `transmissions` | M12, each SF++ transmission counted once, never per receiver: `total`, `text_frames`, `useful` (at least one node filed a new text from that transmission), `redundant` (none did), `relay` (a forwarded copy, which takes precedence over useful/redundant) and `no_text` (adverts, requests, listings); `by_kind` gives frames, airtime and the same split per kind. `texts_carried`, `texts_delivered`, `copies_after_first` (on-air copies of each distinct text after the first transmission that delivered it anywhere; `total`, `per_text`), `never_delivered_texts` and `never_delivered_transmissions`. Copies are counted for item frames only: a coded frame recovers several texts at once |
| `repair_lag` | for each archive and scored text it did not hear on the air or compose itself: the seconds until it held the text, counted from the text first being held by any archive. `packet`: holes of an archive that was on the air when the text was composed; `session`: holes of one that was away, counted from its return. Each group gives `pairs`, `repaired`, `unrepaired`, `p50_s`, `p90_s`, `p99_s`, `max_s` of the repaired lags, and `missing_after_1h` and `missing_after_6h`: the share of holes still missing after that long, over the holes old enough to be judged by the run's end (`_of` gives how many were). A text held at the end with no first-held record is not a hole |
| `archive_backlog` | per archive, over samples every `step_s` (300 s) while the archive was on the air: the texts some archive holds that it does not yet; `mean`, `p90`, `max`, `end`, `samples`. Read from first-held times, so it needs no trace |
| `history_repair` | the damaged warm start on its own, from the preload alone: `objects`, `step_s` (3600), `archives` (per archive `repairable`, `initial_held`, `dropped`, `held_end`, `share_end`, and `series` of `t_s`, `held`, `share` at the start, every `step_s` and the end), and `share_end` as a distribution. The repairable set is fixed at the start: what the archive held plus what any archive reachable from it held. `None` without a preload |
| `session_catchup` | one entry per return of an archive the scenario registered (T2): the recoverable set is the scored texts some other archive on the air held and the returning archive did not, fixed at the return; `recoverable`, `missed` (including texts no other archive held), `held_by_end`, and `tau_50_s`, `tau_90_s`, `tau_100_s`: seconds from the return until the archive held that share of the set (None: the run ended first); `censored`. Texts arriving after the return are not in the set |
| `node_cost` | `per_node`: parallel lists over all nodes of `tx_mean`, `tx_peak` (the last-hour TX share, sampled every 30 s), `tx_ge_gate_share`, `tx_ge_cap_share` (the share of samples at or over half the region duty cycle and at the cycle), `chutil_mean`, `chutil_p90`, `chutil_peak`, `chutil_ge_polite_share`, `chutil_ge_max_share` (channel utilisation at or over 25% and 40%), `polite_closed_share`, `send_closed_share` (share of samples the 25% and 40% gates are closed, counting the half-duty air limit per node), `main_tx_s` (all airtime), `sfpp_tx_s`, `duty_blocked` (sends refused by the duty cycle). The shares of samples are the share of the run a gate set at that threshold would have been closed. `summary`: the hottest node, counts of nodes over each threshold, the mean and maximum of each closed share over all nodes and separately over the archives (`polite_closed_archive_mean`, `send_closed_archive_mean`, their maxima, `archive_nodes`), `sfpp_share_of_airtime`, `top_sfpp_senders`; `gate`: the thresholds used |
| `gate_activity` | M19: `enabled`, `refusals_total`, `refusals_by_kind` (traffic kind, e.g. `sr:advert`, `sr:item_request`, `sr:item_frame`), `refusals_by_reason` (channel or air), `refusals_by_node` (per node: `total`, `by_kind`, `by_reason`), `drain_retries` (refused frames tried again at the drain tick), and the thresholds. The refusal and retry tables are empty when `--util-gate` is off |
| `mesh_counters` | the mesh's own counters the bench result did not carry: `duty_blocked_sends`, `sends_while_offline`, `queue_drops`, collisions and the rest |
| `inputs` (beside `scorecard`) | for a run on a topology file or a replay CSV: its `path`, `bytes` and the first 16 hex digits of its `sha256`, so a result names what it loaded by content |
| `airtime` | M21, per node and with one bucket each today: `channels` (`["0"]`) and `presets` (the run's preset), `per_node.node`, `sfpp_s`, `all_s`, `sfpp_by_channel_s` and `sfpp_by_preset_s` (both equal `sfpp_s` while one channel and one preset are modelled), and `one_bucket`. Its `by_kind_s`, `sfpp_by_kind_s` and per-phase `phases` (names, edges, SF++ airtime by kind and total) are the M3 split. Replaces the old main/catch-up ledger: no catch-up preset or second radio is modelled |

**The utilisation gate (M19).** `--util-gate` applies the firmware's thresholds at its hook
points: an advert and an exchange start (a pull) need channel utilisation under 25%, every send
under 40%, and both need the last hour's TX under half the region duty cycle. The frame is tested
when it leaves, not when it is reserved, so a frame queued on a quiet channel is refused if the
channel fills first; a refused served frame spends its drain slot but not the serve budget. A
refused advert waits for the next advert interval. A refused pull is released with its attempt
uncounted, and a refused range-arm request, range start or mid-exchange item request is deferred
one drain interval (`--pacer-interval-s`) rather than dropped; a refused enum item request is left
to that retry instead of also registering the normal one. An explicit `--duty-cycle-percent` is
the firmware's `override_duty_cycle`, so the air half of the gate is bypassed (the channel half
still applies). `gate_activity` counts refusals by traffic kind, node and reason, and `node_cost`'s
`polite_closed_share`/`send_closed_share` give the share of sampled time each node's gate was
closed. Runs with the flag pair against the same seed without it; M19's effect is the paired change
in M15, M13, M16 and M3.

**Paired differences.** `python -m sfpp.scorecard paired DIR` finds the shared off control in each
world and pairs every on arm with it, and pairs the no-absence control of the same arm and transport
for the session cost. It reports, over seeds:

- **M1**, ordinary-node coverage per node on minus off, over nodes online at least half the run:
  the per-seed mean, p10, p50, p90 and the share with no gain, then the mean of the per-seed means
  with a two-sided 95% t-interval and the worst seed.
- **M1 possible set**, the same paired difference for reachable nodes only, each run dividing by
  its own possible set (what a reachable archive holds at the end plus what the node heard live).
  Reported as `m1_possible` beside `m1`; a run whose results predate the set yields no row, never
  a zero.
- **M3**, session SF++ airtime: the with-absence run minus the no-absence control, in seconds.
- **M4**, collateral: live-text p10 and mean reception and the busiest node's utilisation p90, on
  minus off. The live figures come from the scorecard's per-node live counts when present, so a T2
  cell (whose D19 live p10 is deliberately unscored) still reads; otherwise from `d19`.
- **M19**, gate effect: a gated arm is paired with the same seed's ungated run on the same world,
  not with the SF++-off control. The printed block is gated minus ungated for M15 archive coverage,
  M13 catch-up, M16 repair lag and M3 SF++ airtime, plus the gate arm's archive-only polite and
  send closed shares. The gate is part of the arm's identity, so gated and ungated runs never pool.

A world with no control prints `-` for that row, never a zero. `--json` writes the per-seed rows
beside the intervals. The off control is a result file like any other and is excluded from `stored`.

## 8. Two checks that would have caught real bugs on day one

The full list is [TRAPS.md](TRAPS.md) - ten defects that each produced a plausible wrong number,
with the assertion that would have caught each and where that assertion lives now. These two are
here because they were in the JSON all along and were read past for three rounds.


Both of these are in the JSON and both were ignored for three rounds:

- **`queue_drops` against `transmissions`.** A backoff cap was discarding about two thirds of all
  rebroadcast attempts, including the archive's own packets, and every airtime figure from rounds one
  to three was measured through it.
- **Identical rows across a swept arm.** Two arms have been silently inert - accepted on the command
  line, stored, never read - and both produced well-formed tables supporting the opposite of the truth.
  Every discrete flag has since been run on both sides and its reports diffed, so none is inert now;
  the ones that need a second flag before they do anything are listed in §10.4, and a sweep over one
  of those without its enabler produces exactly the same symptom.

And the standing one: **`silent_losses` must be zero.** A checksum that closes over two unequal sets
would falsify the design. Across roughly 280 runs, two bucket regimes and both protocols, it never has.

---

## 9. Register: what this iteration is built from

Four separate bodies of work, none of them ours alone. Recorded here so credit is attributable and a
re-sync is a diff rather than an archaeology exercise.

| Layer                                                              | Drawn from                                                               | Version / commit                                   |
| ------------------------------------------------------------------ | ------------------------------------------------------------------------ | -------------------------------------------------- |
| Radio physics, topology, collision model                           | **Meshtasticator**, upstream `master`                                    | `17ceb82`                                          |
| Terrain, clutter, capture-aware RF, dynamic CR/TX-power            | **Komzpa**, `codex/pr33-remaining-optimizations` (Meshtasticator PR #77) | `ec0a51e`                                          |
| Firmware-preset sync (stacked under the above)                     | **powersjcb**, Meshtasticator PR #33                                     | in `ec0a51e`                                       |
| MAC and routing rules, per-node NodeDB, board/role census          | this repo's 2.8 fold-in                                                  | `95c387bc6`, `95b7651b9`, `8c2b17145`, `6de4495d4` |
| SF++ set reconciliation, the chain incumbent, sweeps and reporting | `sim/sfpp/`, written here                                                | `7dcae53d5` onward                                 |

**Komzpa's stack is the reason there is a credible radio model at all.** Upstream `master` still carries
2.1-era physics; the SRTM terrain, OSM land-cover clutter, capture-aware physics with a real collision
model, and the dynamic coding-rate and TX-power policies are all PR #77, which itself stacks powersjcb's
preset sync from PR #33. None of it is merged upstream, so vendoring it was a fork-and-own decision - see
`sim/meshtasticator/UPSTREAM` for the exact merge, the one conflict resolved (`batchSim.py`, upstream #83's
keyword-argument form kept), and the re-sync recipe. PR #78's Burning Man scenario is **not** included.

**What of it this transport actually calls**, because vendoring is not using and the difference
decides what a result rests on:

| Komzpa module                                     | Called? | Where                                          |
| ------------------------------------------------- | ------- | ---------------------------------------------- |
| `lib/terrain.py`, `lib/srtm.py`                   | yes     | `--scenario`, via `sfpp/terrain.py` (§5.10)    |
| `lib/clutter.py`, `lib/osm_clutter.py`            | yes     | same - and the larger of the two terms on Batumi |
| `lib/phy.py`, `lib/radio_loss.py`, `lib/config.py` | yes     | the link budget and the PER curve, throughout  |
| link calibration (in `radio_loss`)                | yes     | scenario-carried, refusable with `--no-link-calibration` |
| `lib/dcr.py` (dynamic coding rate)                | partly  | the mesh TX path reads the Config DCR policy when `--dcr` is on; `--coding-rate-ladder` is a separate branch behaviour |
| `lib/dtp.py` (dynamic TX power)                   | partly  | the mesh TX path lowers an addressed packet's power when `--dtp` is on; never above the ceiling |
| `lib/link_model.py`                               | partly  | its decomposition is reproduced in `_build_links` so this transport's own per-node gains and per-pair skew survive; the function itself is not called |

The other direction works too: a scenario composes with everything this transport added, so
`--scenario batumi --noise-profile all --duct-per-hour 1 --profile 2.4 --legacy-fraction 0.3` is a
single run over real geometry and real ground.

`sim/sfpp/analytic/` is a fifth, independent line: a closed-form model kept deliberately separate as a
cross-check on the event simulator rather than folded into it.

### 9.1 Firmware versions the transport can imitate

`--profile` selects which firmware's rules to obey - a **release series**, taken at the final release
of that series:

| Profile  | What arrives in that series                                                                                                                                                                   |
| -------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `2.4`    | the floor. CW 2-8, SNR range to 15 dB, router offset, quantised slots, utilisation backoff, reliable retransmission at 3 attempts, a flat 100-entry NodeDB and a flat congestion coefficient  |
| `2.5`    | the late-rebroadcast window and the queue ordering that goes with it (late first, relayed preferred), `ROUTER_LATE`, `CORE_PORTNUMS_ONLY`, CW 2-7, congestion scaled per preset                |
| `2.6`    | next-hop routing, CW floor to 3, SNR range narrowed to 10 dB, per-board NodeDB sizing                                                                                                          |
| `2.7`    | next-hop and traceroute **learning**, role-aware cancellation, `CLIENT_BASE`, favourite-and-base early rebroadcast, hop preservation and hop upgrade, congestion scaled on SF and bandwidth    |
| `2.8`    | this tree, and **not a released series yet** - every mechanism below carries `EXPECTED_TAG` (`v2.8.0-expected`) in `FEATURE_TAG` rather than a release tag, so a run on this profile is the tree and not the last tag. Traceroute corroboration, the overflow route cache, last-byte ambiguity resolution, RouteHealth, the warm store, packet signing, the hop-scaling histogram and its recommendation, opaque relay, congestion clamp, 5 unicast attempts |
| `legacy` | this transport's own pre-fold-in model - **not a firmware version.** Four of its deviations were never any firmware's behaviour (no router offset, a continuous slot draw, a clamped contention window, a 400-backoff discard), so it must not be read as "2.7 and earlier" |

Each row is **cumulative**: a profile carries everything from the rows above it. A version was dated
by walking the firmware's own release tags for the commit that introduced the behaviour, so the date
is evidence; the claim that nothing else in that series matters is the assumption (§10.2).

`--old-profile` and `--legacy-fraction` run a share of the nodes on a different series, for a
mixed-version mesh. `--profile-flag NAME=VALUE` overrides a single rule, which is where a specific
pathology belongs rather than as a profile of its own.

Three mechanisms are **not in any release** and are switched on explicitly: `--extra-repeats`
(branch `extra-repeats`), `--coding-rate-ladder` (branch `CRCRRCRRR`), and `--dm-mode m4-early-flood`
(written and compiled out at `NEXTHOP_EARLY_FLOOD_ON_UNVERIFIED 0`).

The vendored Meshtasticator's own 2.1-era physics remains reachable in `sim/meshtasticator/` for
comparison, but the SF++ transport does not model behaviour older than `2.4`.

---

### 9.2 The cross-implementation check, and what it needs

`sfpp.check_oracle` is the only thing here that compares this port against the firmware **case for
case** rather than asserting properties of the port alone: it compiles the firmware's own
`PinSketch.cpp` against `sfpp/oracle.cpp` and diffs the two implementations. It therefore needs two
things nothing else here does, and neither can go in `requirements.txt`:

- **A C++ compiler.** `g++` is invoked directly. The binary it produces, `sfpp/oracle`, is not in the
  tree and is not built by the test suite, so a fresh checkout has no oracle until you run the check.
- **PinSketch source**, from one of two places:

  ```bash
  MESHTASTIC_FIRMWARE_ROOT=/path/to/firmware python3 -m sfpp.check_oracle --require
  ```

  A firmware checkout is preferred and is what the check is *for*. Named by
  `MESHTASTIC_FIRMWARE_ROOT`, else a sibling (`../MeshtasticFirmware`, `../firmware`). An explicit
  path is answered with itself or with an error, never with somewhere else, because falling back to
  a sibling once gave 628 passing checks against a tree the caller had not asked for (TRAPS 16's
  shape, found in the firmware-discovery helper).

  Failing that, **the copy in `sfpp/native/`**, which is why this now runs on a runner - CI has no
  firmware checkout, so the one thing standing between the simulator and invented wire bytes used to
  run only on a developer's machine and only when remembered. The fallback says in as many words
  that it is the weaker statement: it proves the transcription matches the copy in this repository,
  not the firmware's current source.

  **A copy that has drifted is worse than no copy at all** - the oracle would compile against it,
  agree with `pinsketch.py`, and report 628 passing checks proving only that two files here match
  each other, the cross-repository guarantee having become a tautology with nothing failing. So
  wherever a firmware checkout is present the two are diffed first and any difference is fatal.
  `sfpp/native/PROVENANCE` records the commit, the sha256 of each file, and the two commands that
  refresh the pair.

  `--require` refuses to skip. It does not make the vendored fallback into a stronger statement,
  and a CI job that means to run this must pass it.

### 9.3 The native decoder, and why it is off

`Sketch.decode` is where a sketch costs anything: Berlekamp-Massey and root-finding over
GF(2^32), measured at **62.9% of a 12-hour 150-node run** - 75.5 s across 199 calls. `sfpp.native_sketch`
routes those 199 calls to the vendored C++ over a pipe. 199 is what makes a pipe viable at all; the
10.1M `mul` calls underneath it would have spent more on IPC than they saved, which is why the
boundary is `decode` and not the arithmetic under it.

```bash
python3 -m sfpp.native_sketch --build               # compile the wrapper before a run
python3 -m sfpp.campaign ...                        # native wherever it can be built
python3 -m sfpp.campaign --decoder python ...       # force the transcription
SFPP_NATIVE_SKETCH=0 python3 -m sfpp.campaign ...   # the same force, as an environment variable
python3 -m sfpp.native_sketch --scale 1.0           # diff both decoders, exit 1 on disagreement
```

The C++ is not free either, and the gap widens with capacity - 12x at capacity 2, 89x at capacity
32, 276x on a capacity-32 sketch held past its capacity, which takes Python 21.6 s to fail to
decode. `BASE` runs capacity 32, and a 150-node 12-hour cell measured **2.45x end to end on a
runner**, fingerprint-identical.

**On by default, and a failure is fatal unless `--allow-python-decoder` is given.** `--decoder
native|python` selects the path explicitly; `--decoder native` keeps the guard, while `--decoder
python` never needs a compiler. The two are the
same decoder rather than believed to be: `test_native_sketch` diffs them on every suite run, and
§9.2 holds the transcription itself to the firmware, so a fallback costs speed and nothing else.
But a build or exec failure now stops the run, because a silent fallback is how a broken build
becomes runs that only get slower. The runner builds the oracle once before the first cell with
`python -m sfpp.native_sketch --build`; the binary is compiled to a temporary file and renamed into
place, so a cell that starts while another is building can never exec a half-written decoder.

**Neither path is silent about which it took.** The run prints it and `decoder` goes into the
report, because a tree that quietly lost its compiler would otherwise show it only as runs that got
slower - and `test_series.fingerprint` drops `decoder`, so a native run and a Python one hash
identically. That is the same claim `test_native_sketch` makes case by case, at whole-run scale.

`verify()` weights its cases by what they cost in Python rather than evenly, and includes
over-capacity sketches on purpose: those misdecode to a wrong set at about 1/c!, and both sides have
to reach the *same* wrong answer, because a misdecode the firmware makes is one the simulator has to
make too. The suite runs a cheap plan that stops at capacity 8; the deep end belongs to
`--scale 1.0` and the `Native sketch decoder (manual)` job, since one capacity-32 over-capacity case
is 21.6 s of Python by itself.

Note what this does to runtime history: `seconds_per_sim_hour` is what `collate --history` compares
each block against its own past, and a run decoding 89x faster is not comparable with one that did
not. Blocks will read as a large speed-up once and settle.

## 10. What is simplified, assumed, or not there at all

Every result from this tool is bounded by this section. Three categories, and the difference matters:
**simplified** means the mechanism is present but coarser than the firmware; **assumed** means a
number was chosen rather than measured, and choosing differently would move results; **absent** means
the mechanism is not modelled at all and any question about it has no answer here.

### 10.1 Simplified

| Thing                     | What the firmware does                                           | What this does                                                                                                                        |
| ------------------------- | ---------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------- |
| Cryptography              | real X25519/AES-CCM, real XEdDSA over the encoded payload        | key **possession** and byte **cost** only. Nothing is enciphered and no signature is computed; a node holding a peer's key verifies, one without it does not. `--signed` selects BALANCED for the archives so their 66-byte field is sent; `signedDataFits()` is applied for real |
| Packet encoding           | protobuf, with field-by-field sizes                              | payload lengths are computed from the wire layout, but nothing is serialised. Length is right; encoding cost is not modelled          |
| CAD and channel sensing   | per-symbol CAD against a threshold                               | a slot-time model - `computeSlotTimeMsec` with the region's `wideLora` flag - plus a channel-busy test at the moment of transmit      |
| Collisions                | analogue capture at the receiver                                 | overlap in time on a shared channel, with the vendored capture-aware check. No partial-packet recovery                                |
| Time                      | free-running per-device clocks, drift and NTP-less skew          | one global millisecond clock. Every node agrees on the time exactly                                                                   |
| Reboots and config        | nodes restart, lose state, get reconfigured mid-flight           | a node's role, profile, board and hop limit are fixed for the run. `break_mesh` / `take_down` remove a node without a NodeDB update    |
| Retries                   | full reliable-delivery state machine with per-packet timers      | a retry ladder with the firmware's counts and escalation points, on the simulator's own timer                                         |
| Traceroute                | full `RouteDiscovery` with SNR arrays both ways                  | the route array and the `relay_node` corroboration guard. SNR entries are not carried                                                 |
| NodeDB persistence        | flash-backed, survives reboot, written on a schedule             | in-memory only, with the real hot/warm/cold tier sizes and eviction order                                                             |

### 10.2 Assumed

| Assumption                     | Value                                            | Why it matters                                                                                                                     |
| ------------------------------ | ------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------- |
| **Siting gain** (`--siting-mix`) | roof +6, desk 0, pocket −10, basement −20 dB   | **Not from the firmware and not measured.** The firmware has no concept of siting at all. 26 dB between roof and basement is wide enough to move any result. The default `uniform` is all-desk, i.e. 0 dB, so a run that does not set this flag is unaffected |
| Link asymmetry                 | per-node transmit and receive gain, plus a per-pair Gaussian σ 2 dB | `rssi[i][j]` takes `tx_gain[i] + rx_gain[j]`, so an amplified node is heard where it cannot hear. Siting moves both directions together (a basement is bad to transmit from and to receive in); amplification does not. The amplifier figures are **assumed, not measured** - the firmware knows `tx_power` and nothing about what is bolted to the antenna port |
| **Noise floor** (`--noise-model`) | `thermal`: kTB + 6 dB NF for the preset's bandwidth. `fixed`: the historical single constant, now named as `mesh.VENDORED_FIXED_NOISE_DBM` because `lib/config.py` derives a per-band floor by default and leaving `fixed` to that default would have made the two arms one run | `NOISE_LEVEL` was one number, −119.25 dBm, for every preset - but the sensitivity table beside it is not. Those figures are kTB + 6 dB NF, and each lands **exactly** on its spreading factor's demodulator limit (SF7 −7.5 dB, SF11 −17.5, SF12 −20.0). A fixed floor therefore misstates SNR by 10·log₁₀(bw/anchor): roughly **5 dB optimistic at 250 kHz and 8 dB at 500 kHz.** `thermal` is the default; `fixed` reproduces runs made before this existed |
| **No marginal link** - but delivery *is* probabilistic | every reception draws against `payload_success_probability(rssi, cr, length)`; only pairs above sensitivity are ever attempted | The draw is real and the coding rate reaches it, so a retransmission at a higher CR genuinely is more likely to land. What is missing is the *range*: `neighbours` is thresholded at sensitivity, where the vendored curve already sits at 96%, and it saturates at 99.5% by +3 dB of margin. So the whole probabilistic band is 0.96-0.995, and **a link that works a third of the time cannot exist here at all**. Consequences worth knowing: PHY loss is around 0.7% of reception attempts against 28% to collisions, so contention dominates weak links by a factor of ~56; and raising the coding rate from 5 to 8 buys +0.030 at zero margin, +0.004 at +2 dB and **exactly nothing at +3 dB or more**, which bounds what any CR-ladder result can show. `link_quality.fragile` (margin under 5 dB) and `near_miss` (within 6 dB below sensitivity) size what the threshold hides: 207 against 342 on a stock 60-node mesh. Letting sub-sensitivity pairs deliver probabilistically is the fix, and it is a change to the vendored physics |
| Path loss                      | 3GPP Suburban Macro (`MODEL = 5`)                | one propagation environment for every run. No terrain, no clutter, no per-link environment                                         |
| Diurnal shape                  | `commuter`, 17:1 peak-to-trough                  | invented, not measured. It sets when the mesh is busy, which the whole congestion story rests on                                    |
| Role and board census          | `westcoast-mesh-2026-08`, 1769 real nodes               | measured, but from one metro mesh on one day. Not a global distribution                                                            |
| Profiles `2.4`–`2.7`           | dated by walking the firmware's release tags     | the *date* a behaviour first appeared is evidence; the claim that nothing else changed in that series is not. A profile is a floor - the named behaviours are off, everything unnamed is left at 2.8 |
| Hop-scaling estimator          | firmware arithmetic, exhaustive count as control | the estimator is ported exactly; what a real mesh's hop histogram looks like is the assumption                                      |

### 10.3 Not included

Nothing below is modelled. A question about any of it has no answer here, and a result that would
depend on it is not evidence.

- **R1 only, no R2.** A client can ask for a window of missed texts and be served framed replays; the
  reply/reaction-target fetch (R2) and the claim rule are not modelled. `held` and `union` are still
  archive inventory; `client.recovered` is what an R1 request actually delivered.
- **No region duty cycle only with `--no-duty-cycle`.** The default enforces the selected region's
  limit; without the flag a run can exceed what is legal only if the region's own limit allows it.
- **No MQTT, no internet-connected nodes**, and so no packets arriving without RF provenance beyond
  the one place the traceroute guard tests for them.
- **No terrain and no clutter _unless `--scenario` asks for them_** (§5.10). Without it the world is
  flat and the link budget is distance alone, which is what every run before this assumed. With it,
  Komzpa's SRTM terrain and OSM land-cover code is called for real. Two things to know before
  quoting a terrain result: the packaged Batumi grid is 42 samples over a 16 km extent, which is
  coarse enough that terrain there costs 4.3 dB per pair against clutter's 13.7 and changes which
  pairs are links **not at all**; and a synthetic landform is a plausible shape of ground, not a
  real place, so it prices *having terrain* rather than *having that terrain*.
- **No mobility.** Positions are drawn once and never change.
- **No power model**: no sleep, no battery, no duty-cycled receivers. Every node is listening at all
  times, which overstates reception on any mesh with sleeping clients.
- **No dynamic TX power or dynamic coding rate** as shipped policies - `--coding-rate-ladder` is an
  unreleased branch's behaviour, not the vendored dynamic-CR code, which is also not called.
- **No admin messages, no channel or PSK model, no position precision, no NeighborInfo module.**
- **No firmware-side store and forward**: the SF++ archive here is the campaign's own protocol, not
  the shipped StoreForward module.
- **No regulatory regions beyond the vendored preset table**, and no per-region duty or power policy
  beyond `power_limit`.

### 10.4 Flags that do nothing on their own

Each of these is live, but only once the flag that enables it is set. A sweep over one of them
without its enabling flag produces well-formed identical rows - which is exactly the failure mode
§8 warns about.

| Flag                            | Does nothing unless                                       |
| ------------------------------- | --------------------------------------------------------- |
| `--old-profile`                 | `--legacy-fraction` is above 0                            |
| `--dm-mode`                     | `--dm-transport transport`                                |
| `--coding-rate-ladder`          | there are addressed messages to retransmit, so in practice `--dm-transport transport` with `--traceroute-per-hour` above 0 |
| `--no-adopt-hop-recommendation` | the run is long enough and large enough for a node to reach a recommendation at all |
| `--platform-mix`                | `--max-num-nodes` is left unset - an explicit value overrides every board's own size |
| `--advert-max-interval-s`       | `--trigger aimd`                                          |
| `--window-size`                 | `--bucket-mode window`                                    |
| `--time-bucket-s`               | `--bucket-mode time`                                      |
| `--hops-apart`                  | `--place hops-apart`                                      |
| `--chain-walk-cap`              | `--protocol chain`                                        |
| the `adaptive` JSON section     | `--trace-interval-s` is above 0                           |
| `--hop-spread`                  | nothing - it is already the default. `--no-hop-spread` is the control |

### Replay text accounting

Use `--payload-free-texts count` to count each eligible text packet once per
receiver, even when it has no application payload. `traffic.text_packets`
separates generated, replayed and combined offers and receipts. The default
`ignore` and historical `legacy` reproduce earlier reports.

With `--replay-text-identity on` (capture default), visible replay texts require
a stable opaque sampling_ref or capture_ref. They become synthetic text objects
before origin callbacks and may enter SF++ archives. Use count for paired runs.

### Paired length experiments

`--paired-demand` separates the schedule, size, gate, target and object streams.
Use it on both sides of comparisons. `--length-model normal` keeps existing size
distributions. `--length-model empirical --length-profile PATH` reads a matching
sfpp-length-v1 histogram sidecar and falls back to legacy sizes for unsupported
classes. Inferred DM sizes use the text distribution. Replay rows carry lengths
directly and require opaque sampling references in paired mode.

`traffic.fidelity` records input and demand hashes, frames and milliseconds by
length source, and per-node means of the firmware utilization components. The
components are allocated by the busy interval accounting order. They can differ
from raw overlapping frame durations. Capture wins count receiver decisions
against audible interference before later PHY losses.

### Calculated firmware lengths

`--firmware-lengths` (capture default) sizes generated Routing ACKs and small-enum NAKs
from the selected protobuf oneof, request ID and bitfield (13 B). With ACK proof
enabled by the existing reply policy, its field adds 10 B. The model recognises an
out-of-range incoming channel index and accounts for the 12 B PKC fallback when
the peer's key is known. It has no per-node channel-key inventory.

Generated broadcast store-and-forward traffic assumes the firmware's primary
heartbeat (period 900 s, secondary 0), which encodes as 13 B of Data. The run
records this assumption. Map reports stay uplink-only; status and beacon sizes
retain their profile fallbacks.

### Hidden request model

`--hidden-dm-model` loads an aggregate inference model for its matching profile
and world size (selected by capture defaults for the measured v4-4 profile). It requires `--paired-demand` and
`--firmware-lengths`. A supplied model replaces independent routing with
pooled hidden DM requests and separate residual routing outcomes by cause.
The original routing class remains available when the option is absent.

The schedule fixes each opaque transaction's sender, recipient, time and size
before admission. Missing keys refuse the intended send. An offline recipient
is recorded, and a keyed sender may still transmit. Inferred request Data
lengths have their own distribution, plus 12 B PKC overhead;
`--hidden-dm-size-scale` scales the Data assumption (default 1.0).

Run documents include aggregate intent and admission counts, combined
explicit/implicit acknowledgement success among composed transactions,
explicit destination confirmation among directed transactions, NAKs,
retry exhaustion, late confirmation and right-censoring. Independent expiry
is unavailable in the event model. Endpoint pairs remain in memory; the
intent hash and aggregate model are recorded for paired comparison.

### Capture length models and replay frame sizes

With `--paired-demand --length-model empirical`, a linked length model in the
traffic profile supplies the default `--length-profile`. World-scoped models
validate the profile digest, model digest, topology and ordered index map.
Class-only models carry no world-node histograms. Existing explicit v1 length
files remain supported. Normal-length runs keep the former profile sizes.

The v4-4 model in `sfpp/fidelity-v2` uses reconstructed individual Data
lengths and capture histograms. Each replay input is a length overlay bound
to the existing legacy replay digest; loading it retains all packet identities,
placements and shifted times. Its manifest identifies reused replays and masks. Origin-like traceroute samples are separated from
accumulated routes and replies. With that model, packed route growth and
request-ID framing contribute to subsequent frames, subject to the radio
frame limit.

The eastcoast model uses the recorded radio frame size less the 16-byte
Meshtastic header. The replay-schedule builder's opt-in `--wire-lengths`
also applies this correction to each selected text row, labels the recorded
size `wire_observed`, and writes a separate `-wire` schedule.

### Named length defaults

`--length-defaults legacy` retains the former length, demand, text-identity
and hidden-request defaults. Existing campaign specs name this mode, and
explicit overrides continue to apply. Legacy replays need no sampling reference
unless a paired-demand or text-identity option requires one.

`--length-defaults capture` (the campaign CLI default) selects paired demand, empirical lengths, replay
text identity, payload-free text counting and calculated firmware sizes. It
requires a traffic profile declaring a bound length model. Use legacy mode for the
reference and generated worlds unless a compatible profile is explicitly named.
The measured v4-4
profile also selects its inferred hidden-request model and resolves the
published replay overlays and masks. Explicit switches can override these
choices. The bench CLI accepts both modes and an explicit traffic profile;
its synthetic fixtures retain legacy mode.
