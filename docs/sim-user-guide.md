# Simulator user guide

This is the operating manual for the SF++ simulator, `Meshtasticatom`. It is written for a person
and for an LLM driving the tool. The reference detail lives elsewhere and is linked rather than
repeated: [`configuration.md`](configuration.md) for every modelled switch, [`radio_model.md`](radio_model.md)
for the link budget and propagation, [`metrics.md`](metrics.md) for what a run counts, and
[`../sfpp/README.md`](../sfpp/README.md) for the transport and the campaign options. The automated
campaign runner and its default load-by-preset campaign are described in
[`sim-campaign-runner.md`](sim-campaign-runner.md).

## What it is, and what it is not

The simulator runs the firmware's Meshtastic rules over a synthetic or observed mesh. It models the
radio (path loss, shadowing, noise, interference, collisions and the empirical payload-loss curve),
the MAC and routing rules of a release profile, and the SF++ store-and-forward protocol as a set of
frames on that same air. It is the tool behind the parity batches that compare simulator behaviour
with the firmware line by line.

It is not the firmware. It does not run the C++ and it cannot prove a firmware claim; it measures a
model of one. The known gaps are listed in `../sfpp/README.md` §10 and `../sfpp/TRAPS.md`, and every
result is bounded by them. A run is only quotable when it comes from a committed snapshot, records
its stamp, and uses the same settings as the run it is compared with.

## Worlds

A run needs a world: node positions, links and optionally ground.

- **The synthetic reference world (the default).** With no world flag, the campaign command stands
  on the committed 132-node reference world in `sfpp/worlds/reference/`, generated from a fixed
  seed by `python3 -m sfpp.reference_world --write`. It has no real positions or IDs, and every
  report names it and its hash. Use it when the question is about the protocol or the preset, not
  about one place.
- **A generated world.** `--topology uniform|clustered|corridor|hub|chain|line|mixed` places
  `--nodes` nodes in `--area`, with `--min-dist` spacing. `--scenario` puts ground under it:
  a landform (`flat`, `rolling`, `ridge`, `valleys`, `coastal`, `alpine`) or a packaged real place
  (`batumi`). The scenario decides terrain, clutter and any fitted calibration.
- **A topology-file world (`--topology-file PATH`).** A JSON file from `sfpp.topology_real` or
  `sfpp.pairfit3`: node indices, local metres, roles, archive flags and a directed SNR for every
  link. Its geometry decides the node count and its archive flags decide the archives. An unlisted
  pair is no link. `--topology-file` and `--scenario` are alternatives.

The observed uk-mesh-region worlds and the text replay CSVs are **not in this repository**. They live
under `/home/user/mesh-corpus/uk-mesh-region/` (local only, anonymised indices), with generated files under
`/home/user/mesh-corpus/uk-mesh-region/derived/`. They are built from the observatory's raw link and
multi-hop files:

```bash
python3 -m sfpp.topology_real \
    --out ~/mesh-corpus/uk-mesh-region/derived/topology-ne-narrow-slow-cal3.json
python3 -m sfpp.observed_topology \
    --out ~/mesh-corpus/uk-mesh-region/derived/topology-uk-mesh-region-observed-v1.json --summary
```

`topology_real` fits the radio model to measured links and recorded hops; `observed_topology` keeps
only the pairs that carry evidence and cross-checks them against the raw files. The replay CSV is
built by `sfpp.replay_schedule` from a siphon database; `--replay-texts PATH` reads it. Point a run
at either with the file's path:

```bash
python3 -m sfpp.campaign --topology-file ~/mesh-corpus/uk-mesh-region/derived/topology-uk-mesh-region-observed-v1.json \
    --protocol none --hours 2 --seed 1 --no-charts --out /home/user/Meshtasticatom-sim-results/ne-smoke.json
```

`../sfpp/README.md` §5.12 has the full builder commands, the calibrated files and the replay
variants. The runner's [`sim-campaign-runner.md`](sim-campaign-runner.md) is the supported route for
a campaign on one of these worlds.

## Running

The simulator is a Python package run from a tree that can import `sfpp`. A plain run first:

```bash
python3 -m sfpp.campaign --protocol none --hours 1 --nodes 20 --seed 1 --no-charts \
    --out /home/user/Meshtasticatom-sim-results/plain-1h.json
```

SF++ is opt-in. The default protocol is `none` - a plain Meshtastic mesh on the reference world -
and the plain run above names it explicitly so it reads as a choice. The shipped firmware's SF++
mechanics are one more opt-in, `--mvp` (hole ledger, serve-once, listing and serve cooldowns,
window-aware capacity, the over-capacity skip, addressed items):

```bash
python3 -m sfpp.campaign --protocol sr --mvp --hours 2 --nodes 40 --seed 1 --no-charts \
    --out /home/user/Meshtasticatom-sim-results/mvp-2h.json
```

`--protocol sr` is the sketch arm (the old name); `--protocol enum`, `chain`, `coded` and
`detector` are the other arms, and `--baseline` removes servers and observers entirely.

A paired campaign runs the same seed and world with one setting changed. Two direct runs are a
valid pair when everything else matches:

```bash
for arm in off on; do
  extra=""
  [ "$arm" = on ] && extra="--capture-collision"
  python3 -m sfpp.campaign --protocol none --hours 2 --nodes 40 --seed 7 --no-charts \
      $extra --out /home/user/Meshtasticatom-sim-results/capture-$arm.json
done
```

For many cells, seeds and snapshots use the runner
([`sim-campaign-runner.md`](sim-campaign-runner.md)); it handles the pairing, the spec and the
paired analysis.

### Seeds and pairing

`--seed` makes a run reproducible. A pair shares the seed, the world and every option except the one
under test; `--repeats` or a seed base runs the same cell over several seeds. Do not compare a run
that used `--scale-area`, a different `--mirror`, a different topology file or a different
`--hours` against one that did not: those change the world or the exposure, not the setting.

### Setup switches

The radio, channel and mesh model can be changed without editing code. Every switch is applied to
the run's `Config` after `make_config`, and `--conf NAME=VALUE` reaches any `Config` attribute:

```bash
python3 -m sfpp.campaign --protocol none --hours 1 --nodes 20 --seed 1 --no-charts \
    --interference-level 0.15 --noise-floor-dbm -112 \
    --conf MODEL_SHADOWING_STDDEV=9 --conf PHY_LOSS_MODEL_NAME=snr_payload_v1 \
    --out /home/user/Meshtasticatom-sim-results/switches.json
```

The named switches are grouped in `--help`: radio and channel, collisions, PHY loss, noise, links
and shadowing, interference, timing and CAD, world, and SF++ protocol. `--conf` refuses an unknown
name, refuses a dict or a method, and coerces the value to the attribute's own bool/int/float/str
type. `../sfpp/README.md` §4.3a lists every switch with its default; `configuration.md` explains
what each setting does.

**Which cell reaches a setup switch.** The reference and observed topology files prescribe every
link's SNR, so the radio-budget switches act only on a generated world: `--channel-num`,
`--antenna-gain-dbi`, `--antenna-height-m`, `--configured-tx-power`, `--link-shadowing`,
`--shadowing-mean-db`, `--shadowing-stddev-db`, `--radio-asymmetry-db`, `--noise-floor-dbm`, the
path-loss/`fspl-excess` knobs and the reported-SNR clamps. Clutter switches need a `--scenario` with
a land-cover raster; terrain switches need terrain under the mesh. DCR/DTP need their features
enabled (`--dcr`, `--dtp`); the switch-sensitivity spec has `generated`, `generated-scenario` and
`features` cells for these. Interference and the connectivity map are not modelled on `sfpp.mesh`
and fail loudly if named; `--channel-util-retry-ms` likewise has no periodic-module retry path to space.

The old pre-override flags still work and are the usual route for the main choices: `--preset`,
`--region`, `--tx-power`, `--path-loss-model`, `--noise-model`, `--phy-loss`/`--no-phy-loss` and
`--link-shadowing`/`--no-link-shadowing`. Do not set the same setting twice: `--conf` is applied
last and wins, so a named flag plus a contradicting `--conf` is a run whose report you have to read.

### SF++ protocol switches

`--protocol` picks the arm. Every other option that changes how SF++ behaves is grouped under
**SF++ protocol** in `--help`, beside the radio setup switches. The tables below give each option's
default and what it changes. Unless a value is an arm or a proposal, the option selects a rule the
shipped 2.8 firmware has and the model follows it; arm, proposal and harness values are labelled in
the text. The full archive reference is `../sfpp/README.md` §4.6 and §5; `MODEL.md` and
`MECHANICS.md` have the mechanics. The bench's `--arm` names the same protocol for a bench cell.

#### Arm and archive layout

Models the firmware archive roles and the D1 comparison arms. `--protocol sr`/`sketch` is arm A, `enum` C, `detector` B, `chain` D (retired) and `coded` E; `none` is the paired baseline. The chain, coded and placement options are arms, not shipped firmware.

| Flag | Default | What it changes |
| --- | --- | --- |
| `--protocol` | none | the arm: `none` is a plain mesh and the default; `sr`/`sketch` (A), `detector` (B), `enum` (C), `chain` (D, retired), `coded` (E) turn SF++ on |
| `--baseline` | off | no SF++ servers at all |
| `--servers` | 3 | how many archives to place |
| `--place` | spread | archive placement strategy: spread, routers, beside-router, every-nth, random |
| `--hops-apart` | 3 | target hop separation for the hops-apart placement |
| `--place-stride` | 3 | the step --place every-nth takes along the mesh's principal axis |
| `--bucket-mode` | local | how a server numbers objects into buckets; `local` is the only real one |
| `--window-size` | 32 | objects in the sliding window for --bucket-mode window |
| `--time-bucket-s` | 1800 | window width for --bucket-mode time |
| `--capacity` | 4 | sketch capacity, members per sketch |
| `--sketch-capacity` | 0 | enum-advert sketch capacity 4/8/16; 0 keeps --capacity |
| `--short-id-bits` | 32 | sketch member width in bits |
| `--short-id-salt` | none | firmware short IDs, or a fresh 16-bit salt per advert (charged in the advert) |
| `--scratch-promotion` | on | promote live-heard scratch text into the reconciled bucket, so a follower does not fetch it back; off reproduces the pre-fix scratch-only behaviour |
| `--ground-collision` | off | force the first two objects onto one unsalted short ID, for the collision arm |
| `--signed` | off | run the archives under BALANCED instead of the default COMPATIBLE signing policy, so their broadcasts carry the 66-byte field; the rest of the mesh still follows --signature-policy and COMPATIBLE sends none since #12191 |
| `--trigger` | bucket | when an advert is sent: bucket-close, fixed interval, AIMD, or both |
| `--resolve` | hybrid | how a difference is resolved: sketch-as-request, explicit enumeration, or hybrid |
| `--chain-walk-cap` | 4 | abandon a walk after this many round trips per object, so a runaway is visible |
| `--backlog-limit` | 100 | a follower more links behind than this dumps its chain and restarts from the tip |
| `--rebroadcast-timeout-s` | 3600 | re-inject a recovered original only if it is younger than this |
| `--chain-scratch` | on | chain follower scratch/re-injection path; off forces the link walk |
| `--chain-link-bytes` | 0 | override the chain link frame size for calibration; 0 uses the object wire size |
| `--coded-interval-s` | 60 | arm E's bucket-combination cadence |
| `--coordination` | leaderless | leaderless: every archive numbers, advertises and pulls (primary); authority: the G2 oracle cell with one stratum-0 writer |
| `--role-archives` | unset | comma-separated archive positions to replay with --baseline |
| `--role-authority` | unset | authority position to replay with --baseline |
| `--absent-busiest` | off | take the highest-degree archive off-air at placement; the T2/T7 bench scenarios exclude it from writer, targets and followers (D18) |

#### Adverts and exchange

Models the advert and exchange state machine: content-bucket and whole-window sketches, the advert transport, listing and item frames, the exchange lock and the repull rules. Values named `8f`, `8g` are in-flight branches.

| Flag | Default | What it changes |
| --- | --- | --- |
| `--advert-interval-s` | 3600 | advert tick for the sketch and enum arms, and the AIMD floor |
| `--advert-max-interval-s` | 3600 | AIMD advert ceiling |
| `--advert-jitter-s` | 30 | spread on a bucket-close advert |
| `--advert-cadence` | fixed | fixed keeps the base advert interval; scaled doubles after each matching, hole-free interval up to 8x and returns to base on a mismatch, an open hole or a new peer |
| `--advert-hop-limit` | fixed | broadcast adverts at the operator's fixed hop limit, or at the farthest known peer archive's hops plus one, from the peer-archive table |
| `--peer-expiry-s` | 7200 | forget a peer archive not heard for this long (advert hop limit arm) |
| `--advert-transport` | broadcast | broadcast adverts and let anyone hear them, or DM each known peer |
| `--advert-arm` | B | B content-bucket adverts, W one whole-window sketch advert |
| `--advert-rotation` | round-robin | round-robin is the firmware's one bucket per EnumInterval; 8f is newest-changed first plus an on-demand pull of the newest missing bucket |
| `--change-adverts` | off | advertise a changed bucket, floored at half an EnumInterval between sends |
| `--busy-adverts` | firmware | firmware drops an advert that arrives mid-exchange; 8g remembers the behind bucket and pulls it next under the pacer |
| `--bucket-slots` | 0 | fixed advert rotation array for calibration; 0 walks the buckets held |
| `--enum-advert-sketch` | on | charge arm C's advert the firmware's 16-byte capacity-4 sketch (default on); --no-enum-advert-sketch is the plan's sketch-less detector |
| `--window-exchange` | per-node | whole-window exchange state: per-node follows the firmware (15 min idle timeout, then the next mismatching advert pulls again); per-node-suppress is sim 1.53.0 (a failed summary is refused until it changes); global is the model before 1.53.0 |
| `--window-summary` | off | add a W summary to adverts and request per-bucket digests on mismatch |
| `--window-aware-capacity` | off | size the whole-window sketch as max(writes, min(window count, 48)), the firmware's sfpp_window_capacity; also enables the known-over-capacity decode skip |
| `--advert-window-capacity` | 48 | Q2f/Q2g: fixed capacity 48, or adaptive from writes since the previous advert |
| `--elapsed-windows` | off | price whole-set advert and item-frame bytes by declared elapsed windows |
| `--pull-retry` | off | retry a failed ENUM pull with 30 s doubling to 5 min, 8 attempts, giving up past W |

#### Windows, time and retention

Models archive retention, the service window W and the clocks a window is judged by. The liar, clock, joiner, stamp-noise and preload options are harness or scenario arms, not firmware.

| Flag | Default | What it changes |
| --- | --- | --- |
| `--object-time` | rx | rx = obj.rx_time + server clock; stamped = first archive sets a carried stamp |
| `--retention-hours` |  | per-archive time retention, e.g |
| `--retention-rows` | 1000 | archive row cap; the oldest inserted rows are trimmed first (firmware 1,000) |
| `--window-hours` | 0 | service window W in hours; 0 disables the W metrics |
| `--window-margin-s` | 300 | newest in-flight margin excluded from W |
| `--row-age-uncertainty-s` | 0 | under --mvp, the largest extra per-row clock margin in seconds; the same object has the same margin at every archive, so both compute the same window set |
| `--no-time-reference-fraction` | 0 | under --mvp, the share of rows no clock can date; they take part in no window comparison and are evicted first |
| `--stamp-noise-s` | 0 | fixed per-object, per-archive age error, drawn in +/- this many seconds |
| `--tomb-margin-s` | unset | how long an evicted hash stays a tombstone; defaults to --window-margin-s |
| `--wage` | off | per-archive declared retention and window, with scope-limited reconciliation |
| `--wage-tomb` | off | remember evicted hashes for a tombstone margin so an age edge causes no chase |
| `--wage-standard-tiers` |  | map each retention to the largest standard window tier at or below it, e.g |
| `--wage-window-hours` | from-retention | declared window: from-retention, or a fixed number of hours |
| `--liar-archives` | 0 | make this many archives lie about heard_ago_s by --liar-offset-s (D3/M9) |
| `--liar-offset-s` | 3600 | how far a lying archive moves its heard_ago_s claim |
| `--clock-skew-ms` | 0 | standard deviation of a deliberate per-archive clock offset, for D3/M9 |
| `--clock-rise-h` | unset | hour the host clock first reaches NTP, so a heal sweep starts then; unset is good from the start |
| `--track-detection` | off | record time from an object appearing at one archive to another archive first asking |
| `--replay-ordering` | tip | number a replayed object at the receiving tip, or file it by its heard_ago |
| `--joiner-after-h` | unset | hour the rejoining archive comes back; unset is present throughout |
| `--joiner-old-h` | 24 | how old the objects the joiner asks for may be, in hours |
| `--joiner-past-w-h` | 6 | how far past its window the joiner may ask, in hours |
| `--joiner-objects` | 64 | objects the rejoining archive asks for |
| `--joiner-window-h` | 24 | the rejoining archive's declared window, in hours |
| `--joiner-retention-h` | unset | joiner retention when it differs from its window; defaults to --joiner-window-h |
| `--preload-drop` | 0 | bench warm start: share of the shared preload each archive drops, seeded per archive; 0 is off |

#### Serving, pacing and frames

Models the serving path: serve-once, both cooldowns, the hole ledger and its repair scheduling, the pacer, frame body/ID sizes and the shrink-on-loss arm.

| Flag | Default | What it changes |
| --- | --- | --- |
| `--serve-once` | off | skip an object already served to another requester inside the cooldown, or answer the second requester with one broadcast serve and then the cooldown |
| `--serve-cooldown-s` | 900 | serve-once cooldown; 0 is off, the firmware's ServeCooldownS default is 900 s |
| `--listing-cooldown-s` | 900 | with --hole-ledger, one whole-window listing per this cooldown |
| `--hole-ledger` | off | schedule repair from the hole ledger: adverts only add holes, one request in flight, doubling backoff, quarantine; off reproduces today's pull scheduling |
| `--pacer-interval-s` | 20 | one served frame per this many seconds, shared by every serving path (D11) |
| `--pacer-window-s` | 600 | the sliding window for --pacer-max-frames |
| `--pacer-max-frames` | 0 | served frames per archive per --pacer-window-s; 0 removes the count cap |
| `--pacer-budget` | firmware | firmware = one frame per 20 s with no window counter; d11 = 10 s and 30 per 10 min |
| `--item-dedupe` | off | at most one in-flight item request per hash, and splits/fallbacks skip requested/held items |
| `--shrink-on-loss` | off | Q2i Wsf: lower the advert cap and item-frame body while an archive's recent failure rate is high |
| `--frame-body-max` | 168 | fixed item-frame body cap; the shipped size is 168 B |
| `--frame-body-max-node` | unset | per-node item-frame body cap, as PortduinoGlue's sfpp_item_body_max is per process |
| `--frame-ids-per-listing` | unset | short IDs per ENUM_PROVIDE listing frame; unset keeps the firmware's 40 |
| `--frame-ids-per-request` | unset | short IDs per ITEM_REQUEST frame; unset keeps one unsplit request |
| `--archive-frame-slots` | 2 | reassembly slots on an archive; the firmware's default is 2, the plan's 16 is a flag |
| `--length-loss-model` | sim | sim keeps _lost_to_phy's length term, none removes it, steep adds a crystal drift loss that grows with airtime |
| `--steep-loss-tau-s` | 2 | steep: drift coherence time in seconds, survival exp(-(airtime/tau)^gamma) |
| `--steep-loss-exponent` | 1 | steep: exponent on the airtime ratio; 1 is exponential in airtime |
| `--text-lengths-csv` | unset | draw injected text lengths from this CSV's payload_len column, deterministically |
| `--reorder-ms` | 0 | D18 divergent arrival: delay an archive's text filing by up to this many ms, so arrival-order counters see a different order at each archive |

#### Delivery and the client path

Models how a recovered object reaches a node: broadcast, addressed or DM, overheard filing, the R1 client request path, and the addressed-message transport. `--dm-mode m4-early-flood` is written and compiled out in the firmware.

| Flag | Default | What it changes |
| --- | --- | --- |
| `--provide-transport` | dm | item frames to the requester only (dm), to everyone (broadcast), or addressed and routed but readable and filed by overhearers on the channel (addressed) |
| `--overhear-fraction` | 1 | share of ordinary nodes that file an overheard SF++ frame; archives always do |
| `--reply-hop-limit` | fixed | broadcast item-frame replies at the operator's fixed hop limit, or at the request's hops taken plus one or two |
| `--observers` | 6 | ordinary nodes instrumented to report the bystander view |
| `--archive-dms` | off | put DMs in the archive as well as on the air |
| `--dm-transport` | hop-by-hop | route an addressed SR message through the transport: `flood` sends it as the firmware does, addressed with no want_ack so it floods within its hop limit, while `transport` runs a DM's next-hop routing and retry ladder; or walk a precomputed shortest path outside the transport, as every published chain-arm cost was measured |
| `--dm-mode` | directed-with-late-flood | how a DM escalates: never directed, directed until the last retry (the shipped behaviour), or flooding one retry sooner whenever the route is not verified (M4, which is written and compiled out) |
| `--client-requests-per-hour` | 0 | ordinary clients that ask an archive for missed texts (R1); 0 disables the path |
| `--client-fraction` | 0.1 | share of non-archive nodes that are clients when requests are enabled |
| `--client-request-selection` | nearest | R1 addressed to the nearest archive, broadcast without a claim, or broadcast with the deterministic claim rule |
| `--client-outage-hours` | 0 | mean length of a client outage, drawn 0..2x; an assumption, not a measured distribution |
| `--client-outages` | 1 | outages per selected client, spaced through the run (P3/S6) |
| `--sr-retries` | 2 | retries per addressed hop before a reconciliation message is given up on |
| `--util-gate` | off | the firmware's utilisation gate for SF++ traffic: adverts and exchange starts under 25% channel utilisation, every send under 40%, both under half the region duty cycle |

#### Firmware rules and in-flight PR switches

These choose the mesh rules an SF++ packet travels under: release profile, roles, rebroadcast, next-hop routing, congestion scaling and the PR arms. A value named after a PR or branch is not in the release the profile names; `--profile-flag` reaches one rule at a time.

| Flag | Default | What it changes |
| --- | --- | --- |
| `--profile` | 2.8 | which firmware release series' MAC and routing rules to obey, each taken at the final release of that series; legacy is this transport's own pre-fold-in model, not a firmware version |
| `--old-profile` | legacy | the rules the --legacy-fraction share of nodes runs instead of --profile |
| `--legacy-fraction` | 0 | share of nodes running --old-profile rather than --profile, for a mixed-version mesh |
| `--profile-flag` | [] | override one rule, repeatable |
| `--role-mix` |  | assign roles from a measured census instead of --router-fraction |
| `--role-placement` | degree | where the router-like roles go |
| `--router-late-fraction` | 0 | share of nodes placed as ROUTER_LATE |
| `--client-base-fraction` | 0 | share of nodes placed as CLIENT_BASE |
| `--favourite-routers` | off | router-like nodes favourite each other, so relays between them keep their hop limit |
| `--client-base-mode` | develop | CLIENT_BASE duplicate/timing rules: current is the release-profile model, develop is the merged favourite-heard rule, pr12545 is the in-flight favourites-free direct/indirect fill-in |
| `--rebroadcast-mode` | unset | mesh-wide override for every node |
| `--rebroadcast-timing` | current | current SNR slots give high-SNR receivers the larger window; pr12544 reverses the rings |
| `--opaque-hop-cost` | current | current always decrements an opaque relay's hop limit; pr12459 keeps it for a favourite router relay |
| `--zero-hop-relay` | current | current drops a relay at hop limit 0; pr12289 lets a zero-cost eligible packet relay once more |
| `--extra-repeats` | off | RepeatScalingModule: tolerate a second heard copy of a text before cancelling our own queued rebroadcast, unless the mesh is busy (branch extra-repeats, no release has it) |
| `--coding-rate-ladder` | off | raise the coding rate on each retransmission - base, base+1, then 4/8 (branch CRCRRCRRR, no release has it) |
| `--coding-rate-var` | off | choose the coding rate per link from the margin the sender itself has heard: one step toward 4/5 where a link has margin to spend, one step toward 4/8 where it has not |
| `--coding-rate-var-margin-db` | 10 | the margin over sensitivity above which --coding-rate-var calls a link comfortable |
| `--tx-power-var` | off | choose transmit power per addressed packet, coming down to leave --tx-power-var-headroom-db over sensitivity on the link it will use |
| `--tx-power-var-headroom-db` | 6 | what --tx-power-var leaves on the link after coming down |
| `--tx-power-var-broadcast` | off | let --tx-power-var reduce broadcasts too, sized to the weakest neighbour the sender has *heard* |
| `--signature-policy` | COMPATIBLE | config.security.packet_signature_policy for the mesh and every receiver: what a node sends and what it accepts under an unsigned or unverifiable packet |
| `--archive-signature-policy` | unset | signing policy for the designated archives only; unset follows --signature-policy, and --signed is the shorthand for BALANCED archives |
| `--signing-policy-map` |  | per-node signing policy overrides, e.g |
| `--discard-unattested` | on | a Strict archive discards an unattested recovered object's content (verified_hole) instead of holding it (held_undispensable, the default) |
| `--warm-num-nodes` | unset | WARM_NODE_COUNT: identities kept for peers evicted from the hot store, so a DM to them still encrypts |
| `--max-num-nodes` | 120 | MAX_NUM_NODES |
| `--platform-mix` | uniform | board mix, which sets each node's hot store: a named mix, or one board for all |
| `--congestion-mode` | adaptive | adaptive recomputes the broadcast throttle per node from that node's own online count at the moment it sends, as the firmware does; static applies one mesh-wide coefficient for the whole run |
| `--no-congestion-scaling` | off | disable the firmware's node-count broadcast scaling (Default.h congestionScalingCoefficient) |
| `--hop-target-nodes` | 200 | how many nodes the hop recommendation aims to reach; the firmware literal is 40, the observed base tunes it to 200 |
| `--congestion-pivot` | 40 | node count below which nothing throttles at all |
| `--congestion-input` | hotstore | what drives the throttle: the hot store (what the firmware does, and saturates), true mesh size (the unbounded ideal), or measured channel utilisation |
| `--no-adopt-hop-recommendation` | off | compute the hop recommendation but do not apply it, holding the feedback loop open as the control against a mesh whose nodes all adopt it |
| `--hop-limit` | 3 | one hop limit for every node; --hop-spread replaces it with 3-7 |
| `--hop-spread` | on | per-node hop limits 3-7 by centrality, instead of one value for everyone |
| `--no-hop-spread` | on | one hop limit for everyone; the control against --hop-spread |
| `--hop-assign` | observed | observed uses the role-specific configured base from the hearings; centrality is the old edge spread; random isolates the limit |

#### PinSketch decoding

The wire sketch is the firmware's `PinSketch`; only the implementation that decodes it changes here.

| Flag | Default | What it changes |
| --- | --- | --- |
| `--decoder` | unset | `native` (default) is the firmware C++ PinSketch over a pipe; `python` is the transcribed decoder, the same answers by differential test |


#### The PinSketch decoder

The archive advert carries the firmware's `PinSketch` (capacity 4 by default, 16 bytes). Decoding it
is the expensive part, so `sfpp/native_sketch.py` wraps the firmware's own C++ `PinSketch.cpp` and
calls it over a pipe; the Python transcription in `sfpp/pinsketch.py` is the readable copy. The two
are the same decoder, checked case by case on every suite run and against the firmware source by
`sfpp.check_oracle`, including over-capacity sketches that misdecode to the same wrong set.

```bash
python3 -m sfpp.native_sketch --build        # compile sfpp/oracle before a run
python3 -m sfpp.native_sketch --scale 1.0    # diff both decoders, exit 1 on disagreement
python3 -m sfpp.campaign ...                 # native where it can be built, the default
python3 -m sfpp.campaign --decoder python ...  # force the transcription, same numbers
python3 -m sfpp.campaign --decoder native ...  # require native; fails rather than fall back
python3 -m sfpp.campaign --allow-python-decoder ...  # allow fallback if native cannot build
```

The default is **native**. A build or exec failure is fatal unless `--allow-python-decoder` is
given, because a silent fallback is how a broken build becomes only a slower run. `--decoder
native` keeps that guard; `--decoder python` needs no compiler and is the honest way to run a
comparison arm. Either way the run prints which decoder it used and records `report["decoder"]`;
`test_series.fingerprint` drops it, because the two must hash the same.

### How a run records and fingerprints its settings


`--out` writes the run JSON; beside it the run writes a text report under `reports/` and, unless
`--no-charts`, its charts. The JSON carries:

- `opts`: every resolved command-line option;
- `models`: the resolved model stack by name;
- `setup.overrides`: exactly the setup switches that were applied, and
  `setup.fingerprint`, a hash of them;
- `stamp_start`, `stamp_end`, `stamp_ok`: the code stamp (commit plus a hash of `sfpp/*.py` and the
  built decoder) at the start and end of the run.

Two runs of the same commit that differ only by a setup switch have the same code stamp but different
`setup.fingerprint`, so they cannot be mistaken for each other. A run whose start and end stamps
differ is `invalid` and must not be pooled.

## Reproducibility rules

1. **Run from a snapshot, never the tree you are editing.** Make one worktree per commit:
   `git -C /home/user/Meshtasticatom worktree add --detach /home/user/Meshtasticatom-wt/sim-snap-<sha> <sha>`.
2. **Build the decoder before the run.** From the snapshot: `python3 -m sfpp.native_sketch --build`.
   The campaign refuses a dirty tree unless `--allow-dirty`, and a dirty run is marked `dirty`.
3. **Never edit a script a running job is reading.** A change to any `sfpp/*.py` changes the content
   stamp and invalidates the run mid-flight.
4. **One sim job at a time on this 6–9 GB machine.** Wrap long runs so the kernel caps them:
   `systemd-run --user --scope -q -p MemoryMax=2500M -p MemorySwapMax=1G python3 -m sfpp.campaign ...`.
   Start it in the background, do not poll it, and read the result line when it finishes.
5. **Results go under `/home/user/Meshtasticatom-sim-results/`, never `/tmp`.** `/tmp` is cleared and
   a result that is not there cannot be checked.
6. **Quote the commit, the seed and `setup.fingerprint`** with any number, and keep the run JSON.

## Outputs

- **The run JSON** (`--out`): the report described above, plus the mesh (`mesh`), the baseline
  reception (`baseline`), traffic, SF++ counters under `sfpp`, charts' claims and any ground record.
- **The text report** (`reports/<name>.txt`): the same numbers as prose, written by the run.
- **The scorecard.** `python3 -m sfpp.scorecard stored DIR` reads results and traces on disk and
  prints per-cell and seed-spread summaries. `python3 -m sfpp.scorecard paired DIR` prints the paired
  differences against the shared controls with a 95% t-interval and the worst seed.
- **`paired`.** The pairing key is the world and every setting other than the arm; the scorecard
  refuses to pool results with different stamps. `metrics.md` defines each metric and
  `../sfpp/README.md` §7 defines each report block.

## Recipes

**A same-seed A/B of one setting.** Run the control and the arm from one snapshot with the same
seed, world and options, changing only the switch:

```bash
python3 -m sfpp.campaign --protocol none --hours 2 --nodes 40 --seed 7 --no-charts \
    --out /home/user/Meshtasticatom-sim-results/ab-off.json
python3 -m sfpp.campaign --protocol none --hours 2 --nodes 40 --seed 7 --no-charts \
    --capture-collision --out /home/user/Meshtasticatom-sim-results/ab-on.json
python3 -m sfpp.scorecard paired /home/user/Meshtasticatom-sim-results
```

Check first that the stamps agree. For a radio/config switch `setup.fingerprint` must differ; for
an SF++ switch the relevant `opts` field must differ (for example `jq .opts.protocol`) and the setup
fingerprints may match. Identical arms mean the switch did not reach the model.

**A capture-model sensitivity check.** Vary the threshold and the payload-overlap loss around the
capture arm, one setting at a time, and read `traffic.lost_to_collision` beside reception:

```bash
for threshold in 3 6 9; do
  python3 -m sfpp.campaign --protocol none --hours 2 --nodes 40 --seed 7 --no-charts \
      --capture-collision --capture-threshold-db "$threshold" \
      --out /home/user/Meshtasticatom-sim-results/capture-$threshold.json
done
```

**A role or in-flight-PR switch comparison.** Change one firmware-behaviour switch and keep the
world fixed, e.g. `--role-mix westcoast-mesh-2026-08` against the default fractions, or
`--client-base-mode pr12545` against `develop`. The report's `proposals` lists any behaviour no
release ships, so a proposal is never read as firmware.

## For an LLM operating this sim

Before claiming a result, check all of these:

- [ ] The tree is a `sim-snap-<sha>` worktree at the commit you will quote, and `git status` is clean
      (or you passed `--allow-dirty` and will say so).
- [ ] The decoder was built with `python3 -m sfpp.native_sketch --build` before the run.
- [ ] The run used `systemd-run ... MemoryMax=2500M` and no other sim job was running.
- [ ] `report["stamp_start"] == report["stamp_end"]` and `report["invalid"]` is false.
- [ ] The control and the arm have the same `stamp`, the same seed, the same world and the same
      options apart from the one setting.
- [ ] `report["setup"]["overrides"]` names the setting you think you changed, and the fingerprints
      differ.
- [ ] Every flag you used appears in `sfpp/README.md`; CI runs
      `test_every_command_line_flag_is_documented`, and a red run only on docs means an undocumented
      flag.
- [ ] You are quoting the run JSON from `/home/user/Meshtasticatom-sim-results/`, not a console line.

Traps:

- **A dry run whose arms are identical means the arm is not wired.** Compare
  `setup.overrides` and `setup.fingerprint` before believing a null result.
- **Do not edit `sfpp/*.py` while a job runs.** The content stamp changes and the run is invalid.
- **Do not use `--hours` or `--area` as an arm.** They change exposure and geometry; use `--stretch`
  or a same-world switch instead.
- **A plain run is not an SF++ run.** Without `--protocol`/`--mvp` you get a plain Meshtastic mesh
  on the reference world, not the shipped firmware's SF++ mechanics; state which you ran.
- **The uk-mesh-region and replays are not in git.** They are under `/home/user/mesh-corpus/uk-mesh-region/`;
  a run on one names the file by path, size and hash.
- **One sim job at a time.** Two on this box will contend for memory and one may be OOM-killed
  without saying so.
