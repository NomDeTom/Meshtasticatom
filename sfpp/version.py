"""The simulator's own version, stamped into every report, digest, figure and artifact name.

`transport_pin()` already records the commit that produced a run, and a commit is the precise answer.
It is a poor *label*: it does not order (is `b4a5ba4` before or after `feb8673`?), it does not survive a
rebase, and it says nothing about whether two runs are comparable. A result that has to be discarded is
almost never discarded because of one commit - it is discarded because a behaviour changed, and what a
reader needs is a number that says "these two runs measured the same thing".

So both are kept and they answer different questions:

  SIM_VERSION   is this run comparable with that one?
  transport     exactly which code produced it?

**Bump MINOR when a change makes existing results incomparable** - a fixed confound, a changed default,
a corrected measurement. Bump PATCH for anything that cannot move a number: a new output, a chart, a
doc, a test. The history below is the changelog, and it is the only place to look when a stored result
is suspect.
"""

# (version, what changed, and whether it invalidates earlier runs)
HISTORY = [
    (
        "1.0.0",
        "The baseline: everything up to and including the 2.8 fold-in, the sweeps, the cross and the "
        "digest, as it stood when versioning was introduced.",
        None,
    ),
    (
        "1.1.0",
        "Placement draws from its own stream. `random-any` and `random-clients` sampled from the run's "
        "shared RNG, which shifted the traffic generator's later draws - so a randomised placement "
        "carried a different offered load from the control it is subtracted from (measured: 31 texts "
        "and 298 positions against 32 and 289, reach 0.343 against 0.371). Also raises the matrix "
        "sweep from 2 simulated hours to 72 and the cross from 24, so a diurnal cycle is present.",
        "INVALIDATES every earlier result involving `random-any` or `random-clients`, and every "
        "matrix or design figure measured at the old durations.",
    ),
    (
        "1.2.0",
        "Airtime and channel-busy corrections in `lib.phy`, which this transport calls for every "
        "frame. Time on air multiplied by the coding-rate denominator plus four rather than the "
        "denominator, inflating every preset by 37-60% (LONG_FAST 1042 ms against 682 ms at a "
        "40-byte payload), and low data rate optimization was gated on bandwidth rather than "
        "symbol time, so VERY_LONG_SLOW ran without it. The channel-busy draw was quantized and "
        "floored at 10%, so a level of 0.00 still deferred a tenth of all transmissions.",
        "INVALIDATES every earlier result: airtime sets contention, collision overlap, "
        "retransmission timing and channel utilisation, and no run in the archive was measured "
        "with the corrected figures.",
    ),
    (
        "1.3.0",
        "The vendored physics review, which this transport calls for every link. Terrain "
        "diffraction added TERRAIN_FRESNEL_CLEARANCE into the obstruction height and then computed "
        "the knife-edge parameter from it, offsetting v by a constant 0.849 - a grazing path cost "
        "12.91 dB against a true 6.03, and the loss stepped from 0 to 6.03 dB across the clearance "
        "threshold. The clutter model charged its cheapest rate for any class it did not recognise, "
        "resolved a 500 m cell by a fixed order so one pond made a city block read as water, and "
        "applied a 4x coastal discount on a test that `open` - the exporter's default for an "
        "unmapped cell - satisfied on a quarter of all pairs. Link asymmetry was one antisymmetric "
        "draw with no shadowing at all, so link existence was a near-deterministic function of "
        "geometry; shadowing is now a reciprocal 6 dB term on the path, with radio asymmetry kept "
        "separate at 2 dB. The fitted link calibration is now refused beyond its own observed "
        "envelope in the vendored budget as well as here.",
        "INVALIDATES every earlier result over a scenario with terrain or clutter, which is every "
        "matrix and design cell: Batumi's directed link count moves 5033 -> 4813 at seed 7. Flat "
        "generated meshes move too, through the shadowing term.",
    ),
    (
        "1.4.0",
        "The second half of the same physics review, and the corrections it needed. A threshold "
        "derived from a sensitivity table can no longer outlive the noise floor it was measured "
        "against: `effective_sensitivity` is max(datasheet, floor + the spreading factor's required "
        "SNR), so Batumi's -110.5 dBm median raises LONG_FAST's threshold from -131.5 to -128.0. "
        "The floor itself moves - a median with correlated spread, clamped below by kTB - and every "
        "threshold derived from it moves with it: delivery, the CAD floor, the capture audience and "
        "the ducted audience each read the receiver's own band for the frame, where a NoiseField "
        "excursion previously arrived only as an RSSI penalty inside the PER curve and so could "
        "fail a packet but never take a link down (measured: 19 directed links differ in existence "
        "between two instants at 6 dB of spread, where none could before). `NOISE_LEVEL` derives "
        "from the preset's bandwidth instead of being one constant across a 15 dB range of thermal "
        "noise, and the payload curve is anchored to the modem's own requirement rather than to an "
        "absolute SNR per coding rate. `--noise-model fixed` names the old constant explicitly, "
        "since the vendored default is no longer it. Path loss is floored at free space. On the "
        "vendored side, the channel-utilisation transmit gate defers instead of dropping, reliable "
        "broadcast and unicast carry their two separate firmware budgets, duplicate suppression is "
        "capacity-bounded at 240, and channel-busy time is charged as the union of overlapping "
        "receptions rather than per reception.",
        "INVALIDATES every 1.3.0 result. Batumi's directed link count moves 4813 -> 3754 at seed "
        "7, on the sensitivity correction alone; any run with a noise profile moves again, because "
        "an excursion can now remove a link and not merely dim it.",
    ),
    (
        "1.5.0",
        "Text reach is split by how the text arrived. `baseline.text_reception_mean` counts a text "
        "a node holds by any route, and `_on_overheard_replay` files an archive's replay into the "
        "same set - so a protocol that puts replays on the air raised the headline reach without "
        "the broadcast reaching one node more, while the per-node vectors beside it, taken from "
        "`heard_by_class`, counted only what the radio delivered. The two disagreed by exactly the "
        "bystander pickup rate (measured on a 20-node line: `sr` reads 0.4111 against the per-node "
        "0.3229 at 3 hops, and `none` and `chain` agree to four decimals because neither produces "
        "a pickup). `text_on_air_*` and `text_overheard_*` now report the two paths apart, the "
        "digest carries both beside `text`, and `collate.COST` is `text_on_air`, so an arm can no "
        "longer be credited with a flood improvement for adding a second delivery path.",
        "INVALIDATES no measurement - every number a stored run reported is unchanged - but the "
        "ranking prose and the `price` column in any digest collated before this read the total "
        "where they now read first chance, so a block ranked on `text` is not comparable with one "
        "ranked after.",
    ),
    (
        "1.6.0",
        "A chain walk's replays are overheard like the sketch's. `chain:link_provide` carries the "
        "same replay header as `sr:item_provide` - `chain.on_link_request` puts it there and says "
        "so - but `_on_receive` routed a chain payload to `_on_sr` for servers and to nothing at "
        "all for anyone else, so the chain arm reported exactly zero bystander pickups. Not a "
        "property of the protocol: it puts far more provides on the air than the sketch does, and "
        "on a 20-node line at 3 hops it files 2411 pickups where the sketch files 1004, taking its "
        "text reach from 0.3072 to 0.4910 against the sketch's 0.3974. On-air reach is untouched "
        "in both arms; only what a bystander ends up holding moves.",
        "INVALIDATES every `--protocol chain` reach figure measured before this: the chain arm's "
        "`text` and its comparison against `sr` were both understated. `text_on_air` is unchanged.",
    ),
    (
        "1.6.1",
        "Packets and bytes on the air recorded per kind, beside the airtime that was already "
        "there - `traffic.packets_by_kind` and `traffic.bytes_by_kind`. Three different questions: "
        "airtime is what the channel was occupied for, bytes are what was carried, packets are how "
        "often the mesh had to contend at all, and an archive's share of one is not its share of "
        "another. Output only; no behaviour changes and no measurement moves.",
        None,
    ),
    (
        "1.6.2",
        "CORE_PORTNUMS_ONLY matches Router.cpp. The set was {1, 3, 4, 5, 67, 70} and said nothing the "
        "SR protocol sends is on it; the firmware list also carries 6, 7, 8, 11, 12 and 65, and SF++'s "
        "own portnum 35 since #9127 (v2.7.18). A router in that mode on a 2.7 or 2.8 profile now relays "
        "adverts and replays, as the firmware does; a 2.6 or older one still drops them.",
        "INVALIDATES the `CORE_PORTNUMS_ONLY` arm of every block that sweeps `--rebroadcast-mode` "
        "(`RT-rebroadcast`) on a 2.7 or 2.8 profile: its archive figures (held, union, replays, "
        "bystander pickups) were understated because no router in that arm relayed SF++ traffic. "
        "Runs with every node on `ALL`, the default, are unchanged.",
    ),
    (
        "1.7.0",
        "The transport is re-pinned to develop d0f409678. The sub-GHz slot uses the radio's own CAD "
        "scan: four symbols (4.5 with the half-symbol) on the SX126x/LR11x0/LR20x0 family and two "
        "(2.5) on an RF95/SX127x, with eight symbols on 2.4 GHz, where the post-scan term is float. "
        "Hop scaling now applies only while the smoothed channel utilisation is congested (#11826), "
        "reads politeness from that utilisation, hands a hop back one per roll on a quiet mesh, and "
        "floors the infrastructure roles at 3. An UNSET client text or admin packet is raised to HIGH "
        "and a response to RESPONSE, as MeshPacketQueue::fixPriority does.",
        "INVALIDATES every earlier result: slot time sets the contention window, the router offset, "
        "the late window and the retransmission timer, and the hop-scaling gate changes the hop "
        "limits a run actually adopts.",
    ),
    (
        "1.8.0",
        "Signing follows #12191 at d0f409678. COMPATIBLE, the default, never signs; BALANCED and "
        "STRICT sign broadcasts and NodeInfo/position unicasts; an AES-CCM channel never signs and "
        "overrides STRICT on receive. STRICT exempts routing and key verification, and BALANCED no "
        "longer drops a known signer's unsigned broadcast. `--signed` is now the archive-policy arm "
        "(BALANCED) rather than an extra 66 bytes on top of a signature, and it charges the field "
        "once.",
        "INVALIDATES every earlier result: the default 2.8 run carried 66 bytes on every broadcast "
        "the firmware would have sent unsigned, and the STRICT arm dropped ACKs and routing frames "
        "the firmware accepts. Every SF-signed, SC-signing and STRICT-relay figure moves.",
    ),
    (
        "1.9.0",
        "Rebroadcast mode is per node. A ROUTER now gets its factory CORE_PORTNUMS_ONLY and every "
        "other role ALL (NodeDB.cpp:1858-1866 at d0f409678); --rebroadcast-mode remains a mesh-wide "
        "override. The core allow-list is applied at receive as well as at relay, so a non-core "
        "portnum is not delivered either (Router.cpp:1605-1615).",
        "INVALIDATES every run with routers whose non-core traffic was previously relayed or "
        "delivered under the default. Before v2.7.18 the SF++ portnum 35 is not on the list, so a "
        "2.5/2.6 router now drops it at receive as the firmware does.",
    ),
    (
        "1.10.0",
        "Signed is an archive policy, not a mesh one. `--signed` (and the new "
        "`--archive-signature-policy`) changes the designated archives only; every other node keeps "
        "--signature-policy, so a signed arm no longer adds 66 bytes to every broadcast on the mesh.",
        "INVALIDATES every earlier `--signed`/SF-signed run: its non-archive broadcasts were signed "
        "and 66 bytes too long. Runs without `--signed` are unchanged.",
    ),
    (
        "1.11.0",
        "Replay is framed. An object is split into ITEM_FRAMEs of at most 168 B body, keyed by the "
        "first eight bytes of the message hash, up to four per message, with a 120 s reassembly "
        "deadline and an all-or-nothing hash check (`SfppFrame.h` at sfpp-vectors ebb2ef477). A "
        "missing frame is requested by hash and bitmap and only the missing frames are resent. "
        "heard_ago_s is uint32 seconds, not 64-second ticks, and text lengths are the empirical "
        "corpus distribution rather than a 53 B normal.",
        "INVALIDATES every earlier replay and text result: one 233-byte packet became one to four "
        "168-byte frames, a long text now takes more than one packet, the time claim is finer, and "
        "the offered load has a real tail (140 B and 200 B texts now occur).",
    ),
    (
        "1.12.0",
        "Traffic Management's per-sender rate limit is modelled (`--tm-rate-window-s`, "
        "`--tm-rate-max-packets`; TrafficManagementModule.cpp:1168-1183 at d0f409678): a packet over "
        "the limit is consumed and neither delivered nor relayed, with ROUTING/ADMIN exempt. The "
        "duty-cycle report and enforcement are now distinct: `node_air_util_tx_percent` is always "
        "reported, and `--duty-cycle-percent` enforces the abort at Router.cpp:492-514.",
        "INVALIDATES any earlier run that intended to model a rate-limited relay or a duty-bound "
        "archive: those arms were measured without the drop or the abort. Runs that set neither "
        "knob are unchanged.",
    ),
    (
        "1.13.0",
        "Duty cycle is enforced by default at the selected region's own limit, as Router.cpp:492-514 "
        "does (EU_866 keeps its 10% router / 2.5% other split). New --region selects the plan; "
        "--duty-cycle-percent overrides the limit and --no-duty-cycle disables enforcement.",
        "INVALIDATES every earlier run in a region with a duty cycle below 100%: sends that were "
        "counted are now aborted once the hour's TX share reaches the limit. Runs left on US (100%) "
        "are unchanged unless --no-duty-cycle or an override was used.",
    ),
    (
        "1.14.0",
        "D1's arms are the firmware's: A sends a capacity-4 sketch advert at 1/h and falls back to "
        "C's directed exchange on a failed decode; C sends a sketch-less count+checksum+scope "
        "detector, pulls from the receiver of a mismatch, places recovered objects in the requested "
        "bucket, probes a short-ID collision and suppresses a still-divergent bucket; D remains the "
        "chain. One per-archive pacer (one frame per 10 s, 30 per 10 min, shared) serves every path.",
        "INVALIDATES every earlier `--protocol sr`/enumeration result: capacity and cadence changed, "
        "the old checksum-only enum arm is now C, and served frames are paced. Chain runs are "
        "unchanged except for the shared pacer not applying to them.",
    ),
    (
        "1.15.0",
        "The bench scenarios (T2/T6/T16/T7) and a --min-dist flag so their short links can be "
        "placed. The chain arm now has the bench's one stratum-0 writer: only the authority "
        "announces, where every archive used to, so a follower's tip can no longer repair the "
        "writer's missed messages. A server also archives its own originated text, which no "
        "reception could reach.",
        "INVALIDATES every chain-arm catch-up result: the writer-missed (T16) shape no longer "
        "recovers through a follower, matching the firmware; and an archive now holds the texts it "
        "originated, so its chain/bucket counts are higher than before.",
    ),
    (
        "1.16.0",
        "Client hydration (R1). Ordinary clients can take one outage and then ask their nearest "
        "archive for missed texts; the archive pages the window, serves framed replays through the "
        "shared pacer and answers REQUEST_DONE, and the report carries recovered texts, latency "
        "p50/p90 and request/reply bytes. R2 and the claim rule are not modelled.",
        "ADDS a delivery path: runs with --client-requests-per-hour above 0 now have ordinary nodes "
        "recovering replays they did not hear. Runs with the default 0 are unchanged.",
    ),
    (
        "1.17.0",
        "The chain's LINK_PROVIDE is a broadcast, as StoreForwardPlusPlus.cpp's broadcastLink sends "
        "it; the sim had addressed it to the requester, so no bystander could file a walked link.",
        "INVALIDATES every chain bystander-pickup and text_reception figure: walked links are now "
        "overheard like any replay, so a chain run's reach and pickup counts rise.",
    ),
    (
        "1.18.0",
        "The arms follow the firmware's authority model (G2): one root, only the authority assigns "
        "counters while followers keep live text in scratch, collected objects land in the requested "
        "bucket, enum archives do not retry missing frames, and arm C classifies and probes by "
        "32-bit short ID. The list exchange retries ENUM_REQUEST once and still-missing ITEM_REQUEST "
        "IDs twice, as the firmware does. Arm C can charge the firmware's 16 B advert sketch (G15); stores trim by "
        "the 1,000-row insertion-order cap (G17); archives can carry a deliberate clock offset "
        "(G18); an archive gets 16 reassembly slots and an embedded client 2 (G20).",
        "INVALIDATES every D1 arm result: the topology, counter source, enum content and retention "
        "all changed. Runs without `--protocol enum`/`sketch` still move through G17/G18 only if "
        "those flags are set.",
    ),
    (
        "1.19.0",
        "The chain arm matches SFPP-SR 01c069d01: followers keep live texts in scratch and offer one "
        "per authority announce, the authority commits a scratch provide and re-injects the original, "
        "a walk is buffered and committed root-first, the next announce retries a lost link or "
        "request, the BacklogLimit dumps a chain more than 100 behind, LINK_PROVIDE splits over 180 B "
        "with a 30 s second half, and every recovered original is re-injected. Archive reassembly "
        "slots default to the firmware's 2, with --archive-frame-slots 16 behind the flag (G20).",
        "INVALIDATES every chain-arm figure: T16 now recovers from scratch, T2 walks in chain order, "
        "and re-injection adds airtime and reach. The reassembly default changes only concurrent "
        "frame sets.",
    ),
    (
        "1.20.0",
        "The R1 claim rule: --client-request-selection nearest|broadcast|claim. A claim request is a "
        "broadcast; each archive waits a deterministic hash(archive, request_id) backoff, the first "
        "answers with REQUEST_DONE and serves, and archives hearing a claim stand down. Duplicate "
        "serves are counted when the claim is off.",
        "ADDS request modes; a run on the default nearest is unchanged.",
    ),
    (
        "1.21.0",
        "Lying archives (--liar-archives, --liar-offset-s) for D3/M9: a selected archive moves its "
        "heard_ago_s claim by a fixed offset, and the client reports the placement error.",
        "ADDS the liar arm; runs with --liar-archives 0 are unchanged.",
    ),
    (
        "1.22.0",
        "Three evaluation arms: salted short IDs (`--short-id-salt per-advert`, with collision, "
        "wrong-decode and persistence counters and a `--ground-collision` case); sliding windows "
        "re-validated beside local buckets; and arm E, random linear combinations of a bucket's "
        "objects padded to one frame and served through the shared pacer.",
        "ADDS arms and metrics. Runs on the firmware's unsalted local buckets are unchanged unless "
        "the new flags are set.",
    ),
    (
        "1.23.0",
        "Arms A and C follow the firmware's second-pass review: one advertising authority, followers "
        "scratch live text, no bucket-close adverts (interval only); A is pull-only and falls back to "
        "C on an empty difference or exhausted item retries; C's default pacer is the firmware's "
        "20 s uniform spacing (D11's 10 s/30 per 10 min behind --pacer-budget d11), the exchange "
        "idle timeout is 15 min refreshed on activity, the probe idle is 30 s, a recovered object is "
        "stored at bucket*32+1, the bucket audit reads counters, C's advert carries the 16 B sketch "
        "by default, and a clock offset also moves the stored rx_time. The chain's follower announce "
        "is restored. Also adds salted short IDs, sliding-window validation and arm E coded repair.",
        "INVALIDATES every A/C/D and evaluation-arm result; the topology, advert cadence, pacer and "
        "counter placement all changed.",
    ),
    (
        "1.24.0",
        "Arm B: a count+checksum detector advert, a sketch request sized to the count difference, "
        "decode into a pull, and fallback to C's list. Adds the runnable D1 campaign script.",
        "ADDS the B arm; the other arms are unchanged.",
    ),
    (
        "1.25.0",
        "Passive reception: --provide-transport broadcast now covers A/B/C item, list and sketch "
        "provides as well as E's coded frames; a requester that overhears a broadcast answer "
        "suppresses its pending exchange; non-server nodes file broadcast item/coded objects. The "
        "bench result reports bystander pickups, per-node pickups and per-follower airtime.",
        "ADDS the broadcast variants and metrics; the default dm arms are unchanged.",
    ),
    (
        "1.26.0",
        "Leaderless is the primary coordination mode: every archive numbers, advertises, pulls and "
        "files overheard answers; the G2 authority mode is the oracle cell. D18 bucket schemes "
        "local/content/time and an --absent-busiest cell; D19 service-target metrics (coverage p10, "
        "never-held share, live text p10, busiest-node channel-util p90 at W = min(24 h, run)) with a "
        "paired SF++-off run and deltas in every JSON.",
        "INVALIDATES earlier D1 arm results: the primary topology is now leaderless, not "
        "authority-to-follower, and every JSON carries the D19 fields.",
    ),
    (
        "1.27.0",
        "M13 and M14: T2 reports per-node catch-up p50/p90; new T17 has two archives reconcile "
        "after one was away while a third, also away, only listens, and reports the overhear share "
        "and lag. Directed item frames now reach only their addressee, so the DM arm has no passive "
        "pickup while the broadcast arm does.",
        "ADDS T17 and the M13/M14 fields; the DM arms' bystander pickup drops to the honest zero.",
    ),
    (
        "1.28.0",
        "Campaign hygiene: every bench result records sim_version, transport_commit and dirty; "
        "bench.py refuses a dirty worktree unless --allow-dirty; run-d1-arms.sh reads ROOT/OUT from "
        "the environment and defaults OUT to d1-arms-<short sha>.",
        "OUTPUT ONLY: no measurement changes, but results made before this lack the provenance "
        "fields and are provisional.",
    ),
    (
        "1.29.0",
        "summarise_d1.py: group means, D19 gates and paired 95% intervals over seeds for every arm "
        "against arm C and the oracle, refusing dirty or unversioned results. Output only; no "
        "measurement changes.",
        None,
    ),
    (
        "1.30.0",
        "--scratch-promotion on|off, default on: a follower promotes a live-heard scratch text into "
        "the reconciled bucket and does not fetch it back; off reproduces the pre-fix re-fetch. The "
        "D1 script includes off cells for A/B/C.",
        "INVALIDATES the A/B/C scratch-off comparison only; the default is the corrected promotion.",
    ),
    (
        "1.31.0",
        "Fifth-pass measurement fixes: M13 at the production 60-minute cadence with several behind "
        "targets and the first archive eligible; T17 isolated to two active archives with an "
        "explicit unscored M14 and lag sign; D18 whole-store local missing, capacity sweep, rx_time "
        "and clock offsets for time buckets, absent archives excluded from the audit; pending "
        "exchange actually cancelled on an overheard list/sketch answer; arm E is a rank-based GF(2) "
        "RLC in archive and bystander paths; salted ground-collision cell; recovered objects enter "
        "sliding windows and window audits; paired off runs saved as versioned results; "
        "ALLOW_DIRTY=1 only.",
        "INVALIDATES every earlier M13/M14/D18/D19/E/salt/window result; the off runs are now "
        "separate versioned results.",
    ),
    (
        "1.32.0",
        "D19's W has 24 h T7 cells, and the loss subset is nodes online for at least half the window; "
        "offline time is accumulated on each node.",
        "ADDS 24 h cells and the online-time subset; shorter cells keep W = min(24 h, run).",
    ),
    (
        "1.33.0",
        "Advert rotation matches the firmware's fixed bucket array: one slot per EnumInterval, and "
        "an empty slot still consumes its turn, instead of skipping empties. Adds --advert-rotation "
        "8f: newest-changed bucket first, with an on-demand pull of the newest missing bucket from "
        "any advert that carries a higher tip. T2/T7 cells at production cadence compare rotation "
        "with 8f for arms A/B/C.",
        "INVALIDATES earlier M13/T2/T7 advert-rotation results; the default now walks empty slots "
        "and every campaign records advert_rotation.",
    ),
    (
        "1.34.0",
        "Sixth-pass fixes: D19 off runs use the same nodes, events and targets with no servers; T6 "
        "accepts hours and cadence; the chain T2 writer is its authority; M13 polls every second "
        "and pools p50/p90 over targets and seeds; T17 marks its extra archive absent; D18 local "
        "audits the whole store; failures.log records the real status; follower airtime includes "
        "the first archive; arm E ranks only the missing columns; D19 needs at least 10 ordinary "
        "nodes or is unscored; SMOKE=1 runs one seed of every cell on and off.",
        "INVALIDATES every earlier result: node count is at least 13, T2 targets are ordinary "
        "nodes, and the writer is fixed; the previous D19 off pairing never attached.",
    ),
    (
        "1.34.1",
        "bench.py passes content/time bucket modes, capacity and scratch-promotion through to the "
        "campaign, so the D18 and scratch-off smoke cells run instead of failing argparse.",
        "Only the runner's cell coverage; the fixes in 1.34.0 are unchanged.",
    ),
    (
        "1.35.0",
        "The follower now matches the firmware by dropping an advert that arrives while any "
        "exchange is open. --busy-adverts 8g remembers the newest behind buckets seen while busy "
        "(bounded, newest first) and pulls them next under the pacer, crossed with "
        "--advert-rotation round-robin/8f. M13 production and T17/M14 cells run 20 seeds; the "
        "rest stay at 10.",
        "INVALIDATES earlier advert-arm results: the default mid-exchange behaviour changed, and "
        "the M13/T17 cells now have twice the seeds.",
    ),
    (
        "1.36.0",
        "Off runs replay the on run's roles: archives, authority, writer, targets and ordinary "
        "population are recorded in the result and passed with --roles-from, and the summariser "
        "refuses a pair whose role lists differ (the chain off writer is the on authority). M13 "
        "targets are other archives by role, never ordinary nodes, and report m13_target_role. "
        "D19's W is the run's text horizon, not the quiet tail, so T2/T16 no longer report false "
        "zero coverage; those catch-up cells are explicitly unscored for D19.",
        "INVALIDATES earlier T2/T16/T17/T7 D19 results and off-run role comparisons; new runs "
        "carry roles and the corrected D19 window.",
    ),
    (
        "1.37.0",
        "T7 24 h is about five times faster: SHA-256 short IDs are cached and item requests use a "
        "per-(bucket,salt) short-ID index instead of rescanning the store. The one-seed 24 h JSON is "
        "identical apart from timing fields. The runner adds PARALLEL=N with atomic mkdir claims, "
        "TIER=1|2|all ordering (tier 1 first for every seed), and a start estimate from measured "
        "short/long cell times. 8g keeps a queued bucket while an on-demand pull is active and both "
        "paths reserve the archive's pacer.",
        "No result changes from the caching; the runner is new.",
    ),
    (
        "1.38.0",
        "Adds the 3-node mutually-in-range calibration shape: 2 archives, one listener, "
        "15 s texts, 1-minute enum adverts, 2 s drain, five-minute chain announces, fixed "
        "advert rotation slots (10 for T2 N20/T17 N20, 3 for N5, 6 for T7) and broadcast T17 "
        "provides. Results record per-node SR tx bytes, the authority's pi_tx_bytes, and T7 "
        "per-outage catch-up p50/max. TIER=calibration is separate from tiers 1/2.",
        "Adds calibration fields/results only; the existing campaign cells are unchanged.",
    ),
    (
        "1.39.0",
        "Runner robustness: on/off cells are claimed separately and claims are released on "
        "failure or signal; a claim older than CELL_TIMEOUT_S with no result is stale; results are "
        "written atomically via .tmp + rename; VERIFY=1 lists expected cells to expected-<tier>.txt "
        "and reports every missing/failed cell, automatically at campaign end. _note_collision "
        "clears the short-ID caches when the ground collision appears.",
        "Runner/cache only; no campaign metric changes.",
    ),
    (
        "1.39.1",
        "Results record their seed and cell name, so the summariser pairs on/off runs of the same "
        "seed. Old results without a seed fall back to __sNN__ in the filename; a two-seed pairing "
        "test guards it.",
        "No metric changes; the frozen b7ef915 results can be summarised.",
    ),
    (
        "1.40.0",
        "Calibration now uses the bench's 3 archives with no ordinary node, 10-slot T2/T17 "
        "rotation, 8-slot T7 rotation, T7's 35 texts over 2 h and 2-12 min outages, and 46-byte "
        "chain links. Adds chain scratch on/off and T17 listener/transport cause cells. Tier 1 M13 "
        "cells preload 8 buckets (256 rows) per archive instead of starting empty; coded bytes "
        "count in sr_bytes.",
        "Changes calibration and tier 1 M13 stores/cadence (12 h runs); earlier M13 results started "
        "with an empty store.",
    ),
    (
        "1.40.1",
        "bench.py passes --chain-scratch and --chain-link-bytes through to the campaign for the "
        "calibration cause cells.",
        "Only the calibration cause cells.",
    ),
    (
        "1.40.2",
        "Calibration results record calibration, preload_buckets, chain_scratch and chain_link_bytes "
        "so VERIFY's duplicate check distinguishes the cause cells.",
        "No metric changes.",
    ),
    (
        "1.40.3",
        "T17's M14 listener can be a listen-only archive: heard objects are read from its whole "
        "store, not only heard_text, matching the bench's listen-only third node.",
        "Calibration T17 M14 only.",
    ),
    (
        "1.40.4",
        "Sketch arm uses the advertised sketch's decoded difference when its local bucket is "
        "empty, instead of escalating to enum, so a one-object repair is not identical to enum. "
        "VERIFY's duplicate check keys the result's cell name, and 8f/round-robin plus "
        "sketch/enum tests cover populated and empty-local cases.",
        "Sketch catch-up/bytes differ from enum for empty local buckets; duplicate check is "
        "cell-keyed.",
    ),
    (
        "1.40.5",
        "The D1 runner claims with an atomic owned lock, trusts a valid result over an old failure "
        "line, fails the campaign when VERIFY finds missing or duplicate cells, compares measured "
        "outcomes (with hours and activity recorded), and keeps each cell's scratch under the "
        "results directory, removed on exit. Results record hours.",
        "No metric changes; runner and result bookkeeping only.",
    ),
    (
        "1.40.6",
        "A bench scenario closes its campaign after the result is taken, so the sqlite scratch "
        "directory is removed instead of accumulating under the temporary directory.",
        "No metric changes.",
    ),
    (
        "1.41.0",
        "D18: enum-family runs honour the requested bucket mode, leaderless; a change advert is "
        "queued per changed bucket, floored at EnumInterval/2; --extra-loss and --reorder-ms give "
        "divergent arrival; results carry hours, the shared root, per-bucket summary agreement and "
        "bucket fill. The runner gains flock-serialised owned claims and a stub-driven shell test.",
        "D18 cells only when the new options are set; existing runs are unchanged.",
    ),
    (
        "1.42.0",
        "The enum advert's capacity-4 sketch is now a confirmation path: a receiver decodes the "
        "difference, promotes what it already heard live, and closes without an enum request when "
        "nothing is missing. --no-enum-advert-sketch keeps the sketch-less detector for the "
        "airtime comparison.",
        "Enum-arm results change; the duplicate outcome check compares within one arm, since enum "
        "with the sketch now follows the same confirmation path as the sketch arm.",
    ),
    (
        "1.43.0",
        "Q2 review: content buckets are the first hash byte (a real prefix), time preload spans "
        "eight windows and has a clock-skew cell, the T2/T7 bench excludes an absent archive from "
        "writer/targets/followers, and the D18 cells pin four archives and leaderless. Adds "
        "sfpp.test_d18 for the rules, metrics, reorder/change-adverts and absent roles.",
        "D18 content, time, absent and line-relay cells; bench gains --servers/--topology "
        "pass-through. Existing local/global cells are unchanged.",
    ),
    (
        "1.43.1",
        "sfpp.analyse_d18 applies the pre-registered D18 thresholds 1-6 mechanically and is "
        "tested on synthetic fixture results.",
        "No metric changes.",
    ),
    (
        "1.43.2",
        "The bench passes --clock-skew-ms through to the campaign and records it, so the D18 "
        "time-skew cells run instead of failing at argument parsing.",
        "Time-skew cells only.",
    ),
    (
        "1.43.3",
        "The D18 T7 loss5 cells actually pass --extra-loss 0.05; they were byte-identical to the "
        "clean cells and the duplicate check caught it.",
        "D18 T7 loss5 cells only.",
    ),
    (
        "1.43.4",
        "Drop the D18 cells the duplicate check proved inert: T2 reorder (targets are off-air "
        "while texts arrive) and T2 time skew (one sample, few windows), and the leaderless "
        "scratch-promotion-off cell. T7 keeps the reorder and skew cells.",
        "D18 cell set shrinks from 46 to 41 cells per seed; no metric change.",
    ),
    (
        "1.44.0",
        "Q2b: --object-time stamped carries a first-hearer stamp in item frames and enum listings "
        "and re-files on a lower stamp; --retention-hours sets per-archive time retention; "
        "--window-hours/margin add W-scoped bucket, window, hole-age and lost metrics; chase "
        "counters are binned by hole age; --sketch-capacity (and --capacity) price the enum "
        "advert sketch. Adds TIER=retention and sfpp.test_retention.",
        "Defaults keep rx time, row-cap retention and no W metrics, so existing cells are "
        "unchanged.",
    ),
    (
        "1.44.1",
        "Restore the T2 time-skew comparison at n = 60 with a matched clean n = 60 cell, so a "
        "time edge is crossed and all five seeds separate; the n = 20 skew cell remains removed.",
        "D18 time cells only; matrix 43 per seed.",
    ),
    (
        "1.44.2",
        "D18 threshold 1 is applied per mode, so threshold 4 ranks only modes whose own cells "
        "converge. Document --window-margin-s and accept the stamp kwarg in the frame test.",
        "No metric changes.",
    ),
    (
        "1.44.3",
        "The enum listing charges the Q2b stamp bytes in enum_provide_bytes as well as on the "
        "wire, so stamped airtime is not undercounted.",
        "Q2b stamped cells only.",
    ),
    (
        "1.45.0",
        "--pull-retry remembers a failed ENUM pull and retries it with 30 s doubling to 5 min, "
        "eight attempts, on the timer and on the next advert from that peer, giving up past W. "
        "Off by default; adds sfpp.test_pull_retry and TIER=retry.",
        "Only cells with --pull-retry change.",
    ),
    (
        "1.45.1",
        "D18 analysis: threshold 1 uses pooled median catch-up (a stall counts as the cell cap), "
        "and threshold 5 reports absent-cell airtime for T2 and T7.",
        "No metric changes.",
    ),
    (
        "1.45.2",
        "Q2b skew correction: the stamped T7 time cells are skew-immune by construction; replace "
        "the inert stamped skew arms with a matched rx-time clean/skew pair per retention, keeping "
        "the stamped clean/loss5 cells for the contrast.",
        "Q2b T7 time cells only; matrix 47 per seed.",
    ),
    (
        "1.46.0",
        "Q2d: --window-summary directed|broadcast adds a W count+checksum to adverts, requests "
        "per-bucket digests over W on a mismatch, and pulls the differing buckets; "
        "--listen-only-archives marks passive archives and --no-outages makes the T7 all-match "
        "control. Adds sfpp.test_window_summary and TIER=q2d.",
        "Only cells with --window-summary change.",
    ),
    (
        "1.46.1",
        "The bench passes --area and --min-dist through, so the Q2d full-range passive cells run "
        "instead of exiting at argument parsing.",
        "Q2d full-range cells only.",
    ),
    (
        "1.47.0",
        "Audit close: the chain announce is the firmware's fixed interval (no 0.8-1.2 jitter), and "
        "the presence model supports --client-outages > 1 per node. Adds sfpp.test_presence.",
        "Chain timing moves; the client presence default stays one outage.",
    ),
    (
        "1.48.0",
        "Q2e: --range-arm A|B and --range-capacity 32|adaptive, a stamped-time range set with an "
        "inclusive W/retention cap, c=4 probe and sized re-request, replies with count/checksum/"
        "tip, depth-4 splitting and listing fallback, and --passive-bystander. Adds TIER=q2e and "
        "sfpp.test_range.",
        "Only cells with a range arm change.",
    ),
    (
        "1.48.1",
        "The T2 absence hook tolerates an off run with no servers, so baseline replays do not "
        "dereference an absent archive.",
        "Baseline replays only.",
    ),
    (
        "1.48.2",
        "Arm A's range items are broadcast (so a passive bystander can overhear them), and a "
        "passive bystander's suppressed request kinds no longer count as sent requests.",
        "Q2e arm A / bystander only.",
    ),
    (
        "1.48.3",
        "Q2e fixed c=32 probes at 32 from the first request, while adaptive probes at 4; the skew "
        "cells use the rx-time shape so clock skew is measurable. This removes the n=2 and skew "
        "no-effect duplicates.",
        "Q2e rA32 and skew cells only.",
    ),
    (
        "1.49.0",
        "Q2f: --advert-arm B|W; W sends one capacity-48 sketch over W with no bucket index, decodes "
        "a difference directly or starts a Q2e range split. Adds whole-window advert/failure and "
        "frame-size fields and TIER=q2f.",
        "Only cells with --advert-arm W change.",
    ),
    (
        "1.50.0",
        "Q2g: --advert-window-capacity adaptive sizes W's advert from writes since the previous "
        "advert; a receiver skips a decode when the count gap exceeds the advertised capacity, and "
        "both skips and failures start Q2e rAad (c4 probe, count-sized re-request), not a fixed-32 "
        "split. Adds whole_window_skips, the capacity distribution and TIER=q2g.",
        "Only adaptive W cells change.",
    ),
    (
        "1.51.0",
        "Q2h: --item-dedupe allows one in-flight item request per message hash across peers and "
        "makes splits/fallbacks skip items already requested or held. Adds duplicate_item_requests "
        "and TIER=q2h.",
        "Only cells with --item-dedupe change.",
    ),
    (
        "1.52.0",
        "Q2c: --passive-share {0,50,most} and --holdoff-adverts {0,1,4}; passive archives advertise "
        "and answer but send no range/enum/item request, and hybrid arms activate after H intervals. "
        "Adds TIER=q2c (175 cells) on the Wdd advert arm.",
        "Only cells with --passive-share set change.",
    ),
    (
        "1.52.1",
        "Q2c hybrid selection keeps the same non-empty passive set as the passive-share arm and "
        "starts the hold-off at the T2 return, not at run start; the selected set stays in the "
        "result after release.",
        "Q2c hybrid cells only.",
    ),
    (
        "1.53.0",
        "Whole-window exchanges follow the firmware (sfpp-latest f9b6a86, SfppExchange.cpp): one "
        "exchange per archive, ended 15 min after its last send, and a summary whose exchange failed "
        "is not pulled again until it changes. The old model was one set keyed by peer and cleared "
        "only when an exchange finished, with no timeout: a lost reply silenced that peer's adverts "
        "for every archive for good. On the uk-mesh-region cal4c topology that stopped all repair after hour 4. "
        "--window-exchange global reproduces the old model.",
        "INVALIDATES every result run with --advert-arm W, where any whole-window exchange can fail "
        "to finish: the Q2f-Q2j advert arms, the Wdd/Wage/Wsf cells, the uk-mesh-region light runs and the "
        "late-absence stall diagnosis.",
    ),
    (
        "1.54.0",
        "A failed whole-window exchange no longer suppresses its summary: after the 15 min timeout "
        "the next mismatching advert starts a new pull, as the firmware does with pull retry off "
        "(sfpp-latest f9b6a86, SfppExchange.cpp rememberFailedPull and the window branch of the "
        "advert handler; enumBucketSuppressed is set only for a suspected short-ID collision). "
        "1.53.0's suppression made an archive give up for good when no new text changed the "
        "summary. --window-exchange per-node-suppress reproduces 1.53.0.",
        "Changes every --advert-arm W cell with window_summaries_suppressed > 0 under 1.53.0 "
        "(Q2c 1,070, Q2i 506, Q2j v2 151, full n60 in Q2f-Q2h). Cells with none are unchanged.",
    ),
    (
        "1.54.1",
        "Bench results carry a `scorecard` section (README 7.9). Archive coverage over the scored "
        "texts alone, with the share any archive holds; ordinary-node coverage by the path each "
        "text came by; the lag until an archive holds a text it did not hear, for packet holes and "
        "for holes made by an absence; each archive's backlog over the run; session catch-up over "
        "the set recoverable at the return; per-node peak TX share of the last hour, channel "
        "utilisation and the share of the run over the gate thresholds; refused sends; airtime by "
        "kind and by scenario phase. The mesh keeps per-node airtime, outage intervals and refused "
        "sends, and the campaign when each node first held each text. `--first-held-out` writes "
        "those times. A protocol-off T2 result no longer fails composing its objects-held fields. "
        "`python -m sfpp.replay_schedule --unique` builds the eastcoast-mesh replay without repeat receptions "
        "of one text (README 5.12); the standard replay is unchanged.",
        None,
    ),
    (
        "1.54.2",
        "Controls for any tier. `--no-absence` (T2 and T7) leaves everyone on the air; "
        "`CONTROLS=off,noabs` in run-d1-arms.sh adds a protocol-off cell and a no-absence cell to "
        "any tier; `TIER=ne` runs the uk-mesh-region cell with those controls. A protocol-off T2 replay "
        "takes the node the protocol would have run on away at the same hours. A result names its "
        "topology file and replay CSV by size and sha256 (`inputs`).",
        None,
    ),
    (
        "1.54.3",
        "The scorecard counts work once per SF++ transmission: useful, redundant, relay, or no text "
        "(adverts, requests, listings), with on-air copies per distinct text after the first that "
        "delivered it. The overhearing bonus is reported in distinct texts (nodes reached per text "
        "and the lag from the original send), and node-text sums stay in the per-node detail. "
        "Airtime is per node by channel and by preset (one bucket each today) and replaces the "
        "main/catch-up ledger; the by-kind and phase split stays (README 7.9).",
        None,
    ),
    (
        "1.54.4",
        "The SF++-off control is shared by every arm of one seed and world in run-d1-arms.sh "
        "(`CONTROL_KEY` names a world; otherwise scenario, preset, seed, tag and the non-transport "
        "options do). `python -m sfpp.scorecard paired DIR` reports M1 per node, M3 session airtime "
        "and M4 collateral against the shared off and no-absence controls, with a 95% t-interval "
        "over seeds and the worst seed. Results record `no_absence`, D19 records `live_text_mean`, "
        "and ordinary coverage carries each node's held count and the run length.",
        None,
    ),
    (
        "1.54.5",
        "`--provide-transport addressed` is decision D26's model: item frames addressed to the "
        "requester and next-hop routed, but channel-encrypted, so every node in range that runs the "
        "filing logic files them. `--overhear-fraction` (default 1.0, every ordinary node and no new "
        "draws) chooses the ordinary share; archives always file. `dm` stays the labelled "
        "counterfactual where only the addressee files, and `broadcast` is the new tier's default. "
        "A result records `overhear_fraction`; T17 labels the transport role.",
        None,
    ),
    (
        "1.54.6",
        "`--preload-drop F` (default 0, off) gives each archive a different, holed warm start: from "
        "the shared preload it drops its own seeded share F of the objects, so the archives must "
        "repair each other's holes. A result records `preload_drop` and `preload_dropped` per "
        "archive; the chain arm refuses it because its link walk needs the whole preload.",
        None,
    ),
    (
        "1.54.7",
        "The whole-window exchange base is fixed. Every non-`global` mode refreshes the idle "
        "deadline on each send, so `--window-exchange per-node-suppress` now reproduces 1.53.0 "
        "exactly. `--pull-retry` with `--advert-arm W` is refused instead of silently doing "
        "nothing, because the window exchange has no failed-pull backoff here. The exchange is "
        "covered end to end through the whole-window advert handler in both modes. README records "
        "the two remaining model limits (window collision suppression and the late-accept window).",
        None,
    ),
    (
        "1.55.0",
        "The scorecard measurements are corrected. M17's union is the archives online at each "
        "sample and scored texts only, so a repaired preload is no longer backlog. M16 times a "
        "session hole from the first time any archive held the text, as the metric defines it, "
        "rather than from the archive's return. M14 counts overheard texts only; requested texts stay "
        "M1's R1/R2 path. M12's useful frames exclude preload recovery and a duplicate-serve count "
        "is recorded. M18 adds the busiest-hour airtime and byte shares, tracked per clock hour "
        "independently of `--reception-bin-s`. M1 splits the online-half cut by whether the node "
        "runs the overhearing logic. The paired reader groups arms across seeds and still selects "
        "each seed's own controls, so it pools instead of printing one table per seed.",
        "INVALIDATES the M1 split, M12, M14, M16, M17 and M18 rows of earlier scorecards; the "
        "standard and damaged baseline rows must be recomputed under this version.",
    ),
    (
        "1.56.0",
        "The firmware's SF++ utilisation gate can be modelled with --util-gate, off by default. "
        "Adverts and exchange starts need channel utilisation under 25% and the last hour's TX "
        "under half the region duty cycle; every SF++ send needs channel utilisation under 40% and "
        "the same air limit. A refused advert waits for the next interval; a refused exchange "
        "start or mid-exchange request is retried at the drain tick without spending a serve pacer "
        "token or charging a failed pull, and a refused item frame keeps its pacer slot. M19 "
        "records refusals by traffic kind, node and reason, and the share of sampled time each "
        "node's polite and send gates are closed.",
        "No result changes without --util-gate. Runs with the flag are a new arm and are compared "
        "against the same seed's ungated run; M19 is new and the gate's effect is the paired "
        "change in M15, M13, M16 and M3.",
    ),
    (
        "1.56.1",
        "The gate build is corrected. The scorecard pairs each gated run with the same seed's "
        "ungated run and prints M19's paired change in M15, M13, M16 and M3; the gate is part of "
        "an arm's identity, so the two no longer pool. A failed-pull start is polite at the send, "
        "as startPendingPull is, rather than 40% at queue time. Advert counters count a "
        "listen-only archive as they did before 1.56.0 when the gate is off. M19 reports archive "
        "polite and send closed shares separately from all nodes.",
        "Gate-off results return to their 1.55.0 values, including --listen-only-archives cells. "
        "Gate-on results from 1.56.0 that used the failed-pull path are superseded; the M19 output "
        "gains the gate pairing and archive-only closed shares.",
    ),
    (
        "1.56.2",
        "The native decoder is built once and replaced atomically, so a parallel cell can no longer "
        "exec a half-written `sfpp/oracle` and fall back to the slow transcription. A build or exec "
        "failure stops the run unless `--allow-python-decoder` is given. Campaigns carry a code "
        "stamp: the commit plus a sha256 over every `sfpp/*.py` and the built oracle, written to "
        "`OUT/manifest.json` before the first cell. Every run records `stamp_start`, `stamp_end`, "
        "`stamp_ok` and `invalid`; a change between them or a difference from the manifest stops "
        "the campaign. The runner refuses a dirty tree unless `ALLOW_DIRTY=1`, and "
        "`scorecard paired` refuses to pool results with different stamps. Offline only; no "
        "measurement moves.",
        "INVALIDATES any result whose `stamp_start` and `stamp_end` differ, and any pool mixing "
        "stamps; previous results have no stamp and can still be pooled among themselves.",
    ),
    (
        "1.56.3",
        "The run guard is corrected. The native decoder is built before the campaign manifest and "
        "the run's start stamp, so a fresh snapshot no longer mismatches its manifest. "
        "`campaign.py` and `sweep.py` refuse a dirty tree like the bench and the runner, with "
        "`--allow-dirty` as the explicit override, and swept results now carry the code stamp. "
        "The pooler refuses a result marked invalid, a result whose start and end stamps differ, "
        "and a pool mixing stamps.",
        "No measurement moves. A dirty-tree campaign or a swept result now carries the stamp and "
        "is refused by the pooler if invalid.",
    ),
    (
        "1.56.4",
        "The relay-cost campaign arms, off by default. `--reply-hop-limit fixed|request-plus-1|"
        "request-plus-2` sizes a broadcast item-frame reply from the request's hops taken; "
        "`--advert-hop-limit fixed|peer-table` sizes a broadcast advert from the farthest known "
        "peer archive plus one, learned per archive from heard adverts (hops, advert-sequence "
        "loss and last heard) and expired by `--peer-expiry-s`. The peer table reuses the "
        "buddy-push loss rule. A result carries `relay_hops` when either arm is on.",
        None,
    ),
    (
        "1.56.5",
        "Serve-once, off by default. `--serve-once skip` is the firmware's rule: a short ID "
        "served or queued to a different requester inside `--serve-cooldown-s` (default 900 s, "
        "0 off) is skipped, while its own requester may re-ask. `broadcast-once` answers the "
        "first different requester with one broadcast serve to everyone, then the cooldown "
        "blocks all requesters. Item frames stay addressed and overheard under the addressed "
        "transport. Adds `serve_once_skipped`, `serve_once_broadcasts` and a `serve_once` result "
        "block.",
        None,
    ),
    (
        "1.56.6",
        "`scorecard.load_results` reads a run's JSON, not every file with a `sim_version`: a "
        "campaign manifest or another metadata file beside the results is skipped, so it can no "
        "longer be pooled as an unstamped cell. Output only; no measurement moves.",
        None,
    ),
    (
        "1.56.7",
        "The firmware's hole ledger can schedule repair with `--hole-ledger`, off by default. "
        "`sfpp/hole_ledger.py` transcribes `SfppHoleLedger.{h,cpp}` at `0f7d47855`: one entry per "
        "missing short ID with sources and per-source attempts and strikes, the oldest due hole "
        "first from the source asked least, one in flight, doubling backoff from 30 s to a 2 h "
        "cap with no attempt limit, drop only past the window, quarantine when every source is "
        "struck, one revival, and a listing hole (short ID 0) for an undecodable mismatch. The "
        "whole-window advert handlers only note holes; a 10 s tick is the only sender. Off "
        "reproduces today's pull scheduling.",
        None,
    ),
    (
        "1.56.8",
        "The hole ledger matches the firmware wiring on `sfpp-step12` (`2435b1fa0`). An undecodable "
        "mismatch notes a listing hole unless the peer is already an open or in-flight hole's "
        "source. A listing adds holes with no delay when it answered us and after one progress "
        "deadline (`2 x (ids + 1) x drain + 30 s`) when overheard; a new hole's delay never moves "
        "its first-seen age. An in-flight request fails at that deadline, every frame from its "
        "source extends it, `failed` doubles the backoff and strikes a source after two attempts "
        "while another remains, and a listing cooldown defers a second listing without spending "
        "an attempt. An object that fails the broadcast filing check strikes its source for every "
        "ID of the request. With `--hole-ledger` the MVP defaults turn on serve-once skip, "
        "window-aware advert capacity and the known-over-capacity skip; `--listing-cooldown-s` "
        "sets the listing cooldown.",
        None,
    ),
    (
        "1.56.8.1",
        "A direct campaign run no longer crashes after the run guard moved decoder activation into "
        "`run_once`: the leftover `report[\"decoder\"] = decoder` in `main` referenced a local "
        "that no longer exists. The decoder is already recorded by `run_once`.",
        None,
    ),
    (
        "1.56.9",
        "Advert cadence, `--advert-cadence fixed|scaled` (default fixed). Scaled doubles the "
        "interval after each advert while every peer heard since the previous one matched and the "
        "archive has no open hole, up to 8x the base interval, and returns to base on a summary "
        "mismatch, an open hole or a newly heard peer. It never schedules an advert per hole. "
        "`--track-detection` records the time from an object appearing at one archive to another "
        "first asking for it; a result with the cadence on carries `advert_cadence`, and one with "
        "tracking carries `detection_latency`.",
        None,
    ),
    (
        "1.57.0",
        "The hole ledger and the scaled advert cadence share one line. Both stay off by default, "
        "so every default-off result is unchanged.",
        None,
    ),
    (
        "1.57.1",
        "The MVP preset, `--mvp`, off by default: one switch for the mechanics the shipped "
        "firmware runs. It turns on the hole ledger, serve-once skip with a 900 s cooldown, the "
        "900 s listing cooldown, window-aware advert capacity with the known-over-capacity decode "
        "skip, and addressed item transport. The result carries an `mvp` block naming every value, "
        "so a reader sees what the preset meant rather than having to resolve argparse. "
        "`--hole-ledger` now also sizes the sketch from the window it covers "
        "(`max(writes, min(window count, 48))`), which its documentation already claimed.",
        "Changes runs with `--hole-ledger` (capacity only); runs without it are unchanged.",
    ),
    (
        "1.57.2",
        "The utilisation gate is modelled at the firmware's hook points. With `--mvp` it is on. "
        "A frame is tested when it leaves, not when the pacer reserves it, so a frame queued on "
        "a quiet channel is refused if the channel fills first; only a sent frame spends the "
        "serve budget. A refused pull is released and its attempt is not counted, so a hole "
        "stays due. The drain retry follows `--pacer-interval-s` instead of a fixed 20 s. A "
        "refused range-arm request, start or continuation is deferred instead of dropped, a "
        "refused enum item request no longer also registers its normal retry, and "
        "`--duty-cycle-percent` is the firmware's override_duty_cycle, bypassing only the air "
        "half of the gate.",
        "Changes gate-on runs only; gate-off runs are unchanged.",
    ),
    (
        "1.57.3",
        "The bench runner passes `--mvp` and each MVP sub-flag through, and a bench result carries "
        "the same `mvp` block as a campaign result. Output and plumbing only; a run without the "
        "preset is unchanged.",
        None,
    ),
    (
        "1.57.4",
        "A ledger item request is window-scoped, as the firmware's kWholeSetBucket pull is: it "
        "names no bucket, so the peer searches its whole store by short ID. The ledger path had "
        "sent bucket 0, so a peer served only objects that happened to sit in bucket 0 and a "
        "returning archive repaired almost nothing. Adds a test for the request's scope.",
        "Changes runs with `--hole-ledger`/`--mvp`; a run without them is unchanged.",
    ),
    (
        "1.57.5",
        "Serve-once records a refusal. In `skip`, a requester refused for a short ID and window "
        "inside `--serve-cooldown-s` is served when it asks again, because it evidently missed "
        "the overheard copy; a requester not yet refused is still refused once, and a broadcast "
        "serve follows the same one-refusal rule. `broadcast-once` is unchanged. This follows "
        "the firmware's `servedToAnother`/`noteServed` on `sfpp-serve-once-retry`.",
        "Changes `--serve-once skip` runs only; every other arm is unchanged.",
    ),
    (
        "1.57.6",
        "The serve-once retry is tightened after its review: each refusal earns exactly one more "
        "serve. A refusal is marked refused, its one retry is served and marked retried, and a "
        "retried requester's later asks inside the cooldown are refused without a new mark. An "
        "item request's IDs are de-duplicated before serving, so a repeated ID cannot spend its "
        "own refusal. `broadcast-once` is unchanged.",
        "Changes `--serve-once skip` runs only; every other arm is unchanged.",
    ),
    (
        "1.57.7",
        "The firmware's serve budget under `--mvp`: the preset sets the pacer to 20 s with 30 "
        "frames in any rolling 10 minutes, and item frames wait in a per-requester queue drained "
        "one frame per turn, round-robin across active requesters, each capped at 30 divided by "
        "the active count in its own 10-minute window. A gate-refused frame spends neither the "
        "serve budget nor the fair share, and is retried at the next drain.",
        "Changes `--mvp` runs only; every run without the preset is unchanged.",
    ),
    (
        "1.57.8",
        "The firmware's comparison quantum under `--mvp`: the window cut is anchored to the last "
        "300 s boundary with the margin, and a whole-window advert is tested one quantum either "
        "side before decoding. The shift whose count is nearest the advert's is decoded; a "
        "count-and-checksum match at any shift means no request. Without the preset the cut stays "
        "relative, as before.",
        "Changes `--mvp` runs only; every run without the preset is unchanged.",
    ),
    (
        "1.57.9",
        "Declared pacing under `--mvp`: the whole-window advert carries the interval one more "
        "requester would see (the round-robin drain or the serve window's fair share, whichever "
        "is slower) as SketchWire's pacing class, and a receiver records it per peer. A pull's "
        "progress deadline is 2 x (frames + 1) x max(own drain, the peer's declared class) + 30 s, "
        "and every frame extends it. Without the preset a deadline stays 2 x (frames + 1) x the "
        "10 s ledger drain + 30 s.",
        "Changes `--mvp` runs only; every run without the preset is unchanged.",
    ),
    (
        "1.57.10",
        "A gate-refused whole-window advert is tried again 60 s later under `--mvp`, not a whole "
        "advert interval later (SfppInternal.h kAdvertRetryMs). The tick keeps the full interval "
        "for an advert that went out, and a run without the preset is unchanged even when the "
        "gate is on.",
        "Changes `--mvp` runs with the gate on; every run without the preset is unchanged.",
    ),
    (
        "1.57.11",
        "The firmware's per-peer request budget under `--mvp`: 12 requests in a 10-minute window, "
        "halved for each recent strike to a floor of 1, with one strike decaying per whole hour and "
        "the fractional hour kept for the next decay. A request is charged only when it goes on "
        "air; a refused pull charges nothing. A hole whose unstruck sources are all out of budget "
        "waits instead of being quarantined. A ledger run without the preset is unchanged.",
        "Changes `--mvp` runs only; every run without the preset is unchanged.",
    ),
    (
        "1.57.12",
        "The firmware's measured peer loss under `--mvp`, transcribed from SfppPeerLink: inbound "
        "loss from advert gaps once the median-of-seven cadence is known after three gaps (gaps of "
        "at least 60 s, at most 8 misses per gap), and round-trip loss from only what the asked "
        "peer delivered out of the request. Both are decaying averages, a peer is rated at 3 "
        "samples and counts as 50% until then, sources are asked lowest loss first, and a failed "
        "request backs off up to twice as long, capped at 2 h. A ledger run without the preset is "
        "unchanged.",
        "Changes `--mvp` runs only; every run without the preset is unchanged.",
    ),
    (
        "1.57.13",
        "The firmware's server ranking under `--mvp`: two strikes demote a peer below every "
        "measured source, the demotion decays with the strike count, and a pull the peer actually "
        "filed lifts it. Peer records are evicted keeping a spent window and a demotion in "
        "preference to an idle record. A ledger run without the preset is unchanged.",
        "Changes `--mvp` runs only; every run without the preset is unchanged.",
    ),
    (
        "1.57.14",
        "Quarantined holes settle into the comparison under `--mvp`: when a source peer's advert "
        "proves the hole is the only remaining difference over that advert's matched quantum "
        "shift, the hole is folded into the summary as a settled row with its checksum "
        "contribution, so the summaries match and neither side chases it. A new source revives "
        "the hole and removes the settled row; an object that arrives removes it too. A ledger "
        "run without the preset is unchanged.",
        "Changes `--mvp` runs only; every run without the preset is unchanged.",
    ),
    (
        "1.58.0",
        "`python -m sfpp.observed_topology` writes the observed-link uk-mesh-region world: only the "
        "cal4c pairs carrying a measured observer link or a recorded hop, cross-checked against "
        "the raw link and multi-hop files, with nodes that have no observed link left out and "
        "indices renumbered. A pair reported from both ends keeps each direction's own SNR; a "
        "one-sided measurement keeps the pair-fit value both ways with its observed spread. The "
        "file is written once to a new name and records its sources by content. Existing worlds "
        "and defaults are unchanged.",
        None,
    ),
    (
        "1.58.1",
        "`--snr-jitter` adds one Gaussian SNR offset per packet per directed link, drawn from a "
        "stream seeded by the run and the two node indices. Off by default, so nothing moves "
        "unless asked. A topology link with at least three observations uses its own spread "
        "((max - min) / 4); a recorded hop or a sparse link uses `--snr-jitter-default-sd` "
        "(default 1.5 dB). The link streams are separate from the mesh's shared RNG.",
        None,
    ),
    (
        "1.58.2",
        "The eastcoast-mesh replay can be mapped onto a topology's connected mesh. "
        "`python -m sfpp.replay_schedule --topology-file FILE` takes the largest component of a "
        "topology file as its target set: sender ranks take the component's node indices in "
        "order, senders and folded recipients past the component size fold by key hash into it, "
        "and no text is originated on a node the world leaves isolated. The report records the "
        "world node count, the component size and its members, and a T2 result records how many "
        "mapped nodes fell outside the component. Without the flag the mapping is unchanged.",
        None,
    ),
    (
        "1.58.3",
        "A damaged warm start is repairable by construction. `--preload-drop` gives each object a "
        "keeper archive in its archive component; no archive drops an object it keeps, and an "
        "archive that cannot reach the keeper keeps the object too, so every hole has a reachable "
        "archive holding what is missing and an archive with no reachable peer drops nothing. The "
        "preload's repair is scored on its own as `history_repair`: per archive, the preload held "
        "over the repairable set fixed at the run start, at the start, every hour and at the end. "
        "It stays out of the scored repair lag, backlog and transmission counts.",
        "INVALIDATES the damaged (`--preload-drop > 0`) cells: their hole sets, and therefore the "
        "M13/M16/M17 and repair-cost rows, move. Undamaged cells are unchanged.",
    ),
    (
        "1.58.4",
        "`python -m sfpp.observed_topology --from-raw` builds the observed-link world from the raw "
        "observer links and multi-hop segments instead of trusting cal4c's per-pair labels. The "
        "measured links keep each observer record's own SNR (less the coding correction) with its "
        "direction; the recorded links are the position-matched segments that pass "
        "`topology_real`'s count floor and long-hop rule, with their counts. A recorded pair no "
        "observer measured takes `--recorded-snr-db` (default 0.0) and is marked "
        "`snr_source: \"default\"`. The file records its raw sources, the component structure and "
        "the filter counts. Existing files and the default builder are unchanged.",
        None,
    ),
    (
        "1.58.5",
        "M1 is also measured against what a reachable node could hold at all. `ordinary_coverage` "
        "adds `held_share_possible` over reachable nodes: each divides by the scored texts any "
        "archive it can reach holds at the end plus the texts it heard live, so a text no "
        "reachable archive holds no longer dilutes coverage. Per-node `possible`, `held_possible` "
        "and `held_share_possible` are recorded; `scorecard paired` reports the paired on-minus-off "
        "as `m1_possible` beside the existing all-node `m1`. The all-node cuts are unchanged.",
        None,
        "1.58.6",
        "Row age under `--mvp`: a row's own clock margin narrows the window's far edge, as "
        "SfppStore::rowWithinWindow applies it, and both archives draw the margin from the "
        "object's hash so they compute the same set. A row no clock can date is excluded from "
        "every comparison and evicted before a dated row; a settled row with no reference stops "
        "matching, and a quarantined settled row is dropped only past the bare window, not its "
        "margin-narrowed edge. A quarantined settle now compares over the peer's declared window "
        "rather than the receiver's.",
        "Changes `--mvp` runs only; every run without the preset is unchanged. Adds "
        "`--row-age-uncertainty-s` and `--no-time-reference-fraction`.",
    ),
    (
        "1.58.7",
        "Authentication classes under `--mvp`. Every live capture is classed as the router sees "
        "it (verified, AEAD, unsigned, too long, unverifiable), and a recovered object is classed "
        "from the receiver's own decrypt and signature evidence rather than the sending archive's "
        "claim. A Strict archive keeps an unattested object as `held_undispensable` (the default) "
        "or discards the content as `verified_hole`; a later verified copy promotes either to "
        "active. A held row is served only to a requester that declared zero signature overhead, "
        "and never a hole. A Strict sender refuses a broadcast it cannot sign, and the signed item "
        "frame body cap is 166 B. The advert carries the sender's signature overhead so peers "
        "cache a requester's declaration.",
        "Changes `--mvp` runs, and a `--signature-policy STRICT` sender's refusal of an unsignable "
        "broadcast; every other run without the preset is unchanged. Adds "
        "`--signing-policy-map` and `--discard-unattested`.",
    ),
    (
        "1.58.8",
        "Content classes at the firmware's current behaviour: text only. An advert, listing, enum "
        "or item request naming another content class is ignored, and an item frame carrying an "
        "advert-only field (`archived_classes` or `signature_overhead`) is refused. The advert "
        "declares the text class and the text-only archived-class mask, which are the absent "
        "fields on the wire and add no bytes. Archiving another class, advertising one by setting "
        "or by request, and per-class summaries/listings/item requests are not in this firmware "
        "and are not modelled.",
        "No measurement moves; the class fields are text-only and add no bytes. Runs without "
        "`--mvp` are unchanged.",
    ),
    (
        "1.58.9",
        "A quarantined settled row is dropped at the window's far edge, as SfppStore's summary loop "
        "compares its age to the passed window, not at the bare window. The far edge is the "
        "quantum-anchored bound already inset by the global margin.",
        "Changes `--mvp` runs only; every run without the preset is unchanged.",
    ),
    (
        "1.58.10",
        "The hole ledger can persist to an attached store: a hole and its sources write as one "
        "transaction on good epoch time, a failed write rolls back, and a clockless boot restores "
        "holes from the last epoch with a restored future first-seen clamped to this boot. The "
        "table stays in memory unless a store is attached.",
        "No measurement moves; no run attaches a store.",
    ),
    (
        "1.58.11",
        "Item frames at the firmware's current limits: a refused object strikes only the ID its "
        "frame names, and only when the frame answers a live pull from that peer and is addressed "
        "to us; a peer may hold only its share of the reassembly slots and recycles its own oldest "
        "at that share; each archive splits to its own item-body cap.",
        "Changes `--mvp` runs only; every run without the preset is unchanged.",
    ),
    (
        "1.58.12",
        "An archive sweeps its store the firmware's way: retention and boot healing advance at most "
        "32 rows per slice and the row cap deletes at most 32 per slice, ten minutes apart with a "
        "100 ms next tick while a sweep is owed. The host clock is probed at most every ten minutes "
        "below NTP, and a rise to NTP starts a heal sweep at once.",
        "Changes `--mvp` runs only; every run without the preset is unchanged.",
    ),
    (
        "1.58.13",
        "The last two content-class receive paths: an advert request for another class is ignored "
        "(a text one is answered at most once per listing cooldown), and a not-held reply for "
        "another class is ignored (a text one strikes only the IDs it names).",
        "No measurement moves; neither path is generated by a run.",
    ),
    (
        "1.58.14",
        "The sim marks as legacy the per-bucket members and exchanges, the per-bucket short-ID "
        "salt path, archive_dms and dm_sent: refactor step 9 deleted their firmware counterpart. "
        "The preset report lists them so an older arm cannot be read as parity.",
        "No measurement moves; the preset report gains a legacy_only_paths list.",
    ),
    (
        "1.58.15",
        "An advert is matched against the own, peer-declared and shared windows, each one quantum "
        "either side, and the matched candidate's far edge is what a quarantined settle uses, not "
        "only the receiver's own window.",
        "Changes `--mvp` runs only; every run without the preset is unchanged.",
    ),
    (
        "1.58.17",
        "The maintenance sweep follows the firmware's scheduler: the first tick sweeps, the "
        "pending change is a boot heal, a clock-rise heal also dates and prunes the settled set, "
        "and retention drops a row at or past its retention age.",
        "Changes `--mvp` runs only; every run without the preset is unchanged.",
    ),
    (
        "1.58.19",
        "Node roles match upstream develop where the sim had drifted: CLIENT_HIDDEN installs "
        "LOCAL_ONLY and LOCAL_ONLY is split from KNOWN_ONLY, so a hidden node relays decoded "
        "traffic on its own channel; CLIENT_BASE relays early only for a favourite heard from the "
        "sender and fills in late when a favourite direct neighbour may have missed a broadcast.",
        "Roles from the world and the default role mix are unchanged; a CLIENT_BASE or "
        "CLIENT_HIDDEN world moves to the develop rule.",
    ),
    (
        "1.58.20",
        "Switches for the in-flight rebroadcast changes, all defaulting to current develop: "
        "--client-base-mode pr12545 (favourites-free direct/indirect late fill-in, -6 dB and "
        "hop_limit 0), --rebroadcast-timing pr12544 (reversed rings and the PR's delay formulas), "
        "--opaque-hop-cost pr12459 and --zero-hop-relay pr12289.",
        "Each arm is opt-in; the default path keeps the develop formulas.",
    ),
    (
        "1.58.21",
        "Under `--mvp` every SF++ frame is queued at BACKGROUND, as SfppExchange.cpp:85 does; a "
        "non-preset run keeps the default priority.",
        "Changes `--mvp` runs only; the SF++ queue order and therefore pacing move.",
    ),
    (
        "1.58.22",
        "The frame-slot share and the refusal strike are preset-only; the strike counts only an "
        "item pull (not a listing pull) and uses the hash recomputed from the reassembled "
        "ciphertext, and a hole keeps at most eight sources.",
        "Changes `--mvp` runs with item frames; the non-preset baseline keeps the old strike.",
    ),
    (
        "1.58.23",
        "A listing page or range reply from a peer we are pulling items from counts as progress on "
        "that item pull even when it answers another requester, extending the deadline; it does "
        "not count as a filled item.",
        "Changes `--mvp` runs when a source serves a second requester; reliability is unchanged.",
    ),
    (
        "1.58.24",
        "A non-matching advert decodes only on the peer's declared window, with the shift whose "
        "peer-window count is nearest the advert's, and only when the peer's window is no wider "
        "than ours; a wider peer window lists the shared set instead.",
        "Changes `--mvp` runs against a peer with a different window.",
    ),
    (
        "1.58.25",
        "The not-held reply touches only IDs in that peer's item pull and does not count against "
        "the peer; a refusal with no IDs releases the listing; an advert request spends the answer "
        "cooldown only when the advert actually sends.",
        "Changes `--mvp` runs with item pulls and advert requests.",
    ),
    (
        "1.59.0",
        "A campaign that names no world stands on a committed synthetic reference world shaped "
        "like the observed uk-mesh-region mesh (132 nodes, the same undirected degree histogram and "
        "hop diameter 6, 10 archives, 47 measured of 606 pairs, the modelled role census), with "
        "a synthetic text schedule generated from the observed schedule's hourly and length "
        "statistics. `sfpp.reference_world` regenerates both files. A plain `sfpp.campaign` now "
        "simulates a Meshtastic mesh with SF++ off unless a protocol or --mvp is named. Every "
        "report records `world` (name and sha256) and `sfpp_enabled`. `--text-per-hour` and "
        "`--position-interval-s`, `--telemetry-interval-s` and `--nodeinfo-interval-s` scale one "
        "traffic class each, so the default campaign can step the offered load.",
        "INVALIDATES every bare `python -m sfpp.campaign` run: it now uses the reference world "
        "rather than a generated uniform mesh, and SF++ is off rather than the sketch. Runs that "
        "name their world and their protocol are unchanged; the rate switches default to the "
        "existing mix and move nothing on their own.",
    ),
    (
        "1.60.0",
        "AirTime's periodic send gates are on by default for position, telemetry, NodeInfo and "
        "neighbour-info: 25 % polite / 40 % impolite, NodeInfo and device telemetry on the "
        "router/sensor roles at 40 %, plus the half-duty air gate, through the same utilgate.check "
        "the SF++ gate uses; --no-channel-util-gate is the off arm. Two default-OFF levers remain: "
        "--firmware-position-dedup uses a per-node position-cell fingerprint, so only an unchanged "
        "position is held to the 6 h 6 min floor and deduped, and --firmware-relay-retx gives an "
        "intermediate next-hop relay the firmware's retransmission ladder and 0-hop ACK. RepeatScalingModule is "
        "aligned with the firmware branch: 16 tracker slots (MAX_TX_QUEUE), oldest-claim "
        "eviction/refresh, the queued-relay portnum cache, the non-broadcast-DM-only opaque "
        "header rule, and the denominator-scaled zero-hop busy estimate.",
        "INVALIDATES every run made with the gate previously off: the periodic modules now stop "
        "originating at the firmware thresholds. Runs that explicitly pass --no-channel-util-gate "
        "keep the old behaviour; the extra-repeats correction changes only arms with "
        "--extra-repeats.",
    ),
    (
        "1.60.1",
        "Five default-OFF reply/response levers from the review plan: --firmware-reply-construction "
        "(response hop, want_ack inheritance, RELIABLE priority, 3/30 min reply throttles), "
        "--firmware-nodeinfo-suppression (12 h requester suppression, 30 min throttle, new-node "
        "and channel-change triggers), --firmware-nodeinfo-direct (cached NodeInfo answers), "
        "--firmware-pki-failure (unknown-key NAK + NodeInfo, 8-byte ACK proof) and "
        "--firmware-traceroute-response (response hop, multi-hop-broadcast refusal, SNR arrays). "
        "All default off, so existing runs reproduce.",
        None,
    ),
    (
        "1.61.0",
        "The firmware-lever review's four corrections. A gate-refused periodic send keeps its "
        "occurrence and retries at the module's own tick: position every 5 s and device telemetry "
        "every 60 s with the send stamp unchanged, while NodeInfo still waits a full interval. "
        "Position no longer tests the half-duty airtime ring (PositionModule.cpp:585 tests channel "
        "utilisation only); telemetry, NodeInfo and neighbour-info keep it. The sender's 6 h 6 min "
        "stationary floor and the relay-side 6 h position dedup are now separate controls, both on "
        "by default (--no-position-floor and --no-position-relay-dedup are the off arms). "
        "TEXT_PORTNUMS is {1, 7}: compressed text is 7 and 8 is WAYPOINT_APP.",
        "INVALIDATES every run made with the old default-off floor/dedup or the old TEXT_PORTNUMS "
        "set, and any send-gates A/B whose refused periodic sends were dropped rather than retried: "
        "refused positions and telemetry now return on the air. Runs that pass --no-position-floor "
        "and --no-position-relay-dedup reproduce the pre-floor position model aside from the gate.",
    ),
    (
        "1.61.1",
        "A gate retry keeps one pending send per (node, kind), as the firmware keeps one pending "
        "send per module: a later periodic occurrence while a refused send is waiting is dropped "
        "rather than queued behind it, so N gated occurrences no longer produce N retry chains. "
        "channel_util_blocked_sends and firmware_gate_blocked_sends still count every retry "
        "attempt; firmware_gate_refused_occurrences counts distinct refused occurrences and "
        "firmware_gate_coalesced_sends counts the dropped later occurrences. The send-gates A/B "
        "reports the refused share from the distinct occurrence count.",
        "INVALIDATES send-gates A/B results made at 1.61.0, where several retry chains could fire "
        "together. Runs whose gate never refused a periodic send are unchanged; the other six "
        "binding A/Bs are read as 1.61.0.",
    ),
    (
        "1.61.2",
        "Gate-retry spacing counters only: delayed_sends, retry_attempts, "
        "delayed_then_close_sends/bytes/airtime_ms, max_retry_wait_s and retry_pending_at_end, plus "
        "the known-error bound (delayed-then-close airtime over position plus telemetry airtime). "
        "Every value is output only; no default, retry timing or packet changes.",
        None,
    ),
    (
        "1.61.3",
        "Adds max_retry_wait_s to the collated results. Output only; no behaviour change.",
        None,
    ),
    (
        "1.61.4",
        "Adds delayed_then_close_bytes to the collated results view. Output only; no behaviour change.",
        None,
    ),
    (
        "1.61.5",
        "Adds the position-class archive hearing shape to the collated results: heard share, "
        "receivers per packet mean/p50/p90, hops 0-7 share and direct SNR p10/p50/p90. Output only; "
        "no behaviour change.",
        None,
    ),
    (
        "1.61.6",
        "Adds a floor-corrected on-air archive heard share and receivers/packet mean for the "
        "position-class hearing shape. Output only; no behaviour change.",
        None,
    ),
]

SIM_VERSION = HISTORY[-1][0]


def version_note():
    """One line naming this version and what it last changed, for a report header or a chart footer."""
    _, what, _ = HISTORY[-1]
    return f"sim {SIM_VERSION}: {what.split('.')[0]}."
