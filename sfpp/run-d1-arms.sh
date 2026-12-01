#!/usr/bin/env bash
# Superseded by sfpp/campaigns/d1-arms.json and `python -m sfpp.runner`; kept as the historical
# tier sweep. The spec is the maintained path and reports a manifest, a summary and paired files.
#
# D1 arms campaign: bench scenarios T2/T6/T16/T17/T7 for arms A/B/C/D/E, both presets, 10 seeds
# (M13/T17 get 20), plus D18, salt and window variants. Each cell is one memory-capped process,
# with a paired SF++-off run. Results are JSON under d1-arms-<sha>/ (OUT default) and each cell is
# claimed with an atomic mkdir, so PARALLEL=N can share one results directory.
#
# Run (read the estimate it prints, and the README):
#   PARALLEL=2 TIER=1 bash run-d1-arms.sh   # Tom's metrics first
#   SMOKE=1 bash run-d1-arms.sh             # one seed of every cell, on and off, clean tree
#   VERIFY=1 TIER=1 bash run-d1-arms.sh     # expected on/off cells; missing/failed list
#   ROOT=/path/to/snapshot OUT=... bash run-d1-arms.sh
#   CONTROLS=off,noabs TIER=ne bash run-d1-arms.sh   # controls for any tier; see below
# OUT defaults to d1-arms-<short sha> (or d1-arms-smoke-<sha>). It never deletes or overwrites.
set -euo pipefail

ROOT=${ROOT:-/home/user/Meshtasticatom-wt/sim-current-reality}
PY=${PY:-/home/user/Meshtasticatom/.venv/bin/python}
SHORT_SHA=$(git -C "$ROOT" rev-parse --short HEAD 2>/dev/null || echo unknown)
if [[ -n "$(git -C "$ROOT" status --porcelain 2>/dev/null || true)" && "${ALLOW_DIRTY:-0}" != "1" ]]; then
    echo "runner refuses a dirty tree: commit, use a frozen worktree, or set ALLOW_DIRTY=1" >&2
    exit 1
fi
ALLOW_PYTHON_DECODER=${ALLOW_PYTHON_DECODER:-0}
SMOKE=${SMOKE:-0}
PARALLEL=${PARALLEL:-1}
TIER=${TIER:-all}
PAIRED=${PAIRED:-1}
if [[ "$TIER" == "calibration" || "$TIER" == "d18" || "$TIER" == "retention" || "$TIER" == "retry" || "$TIER" == "q2d" || "$TIER" == "q2e" || "$TIER" == "q2f" || "$TIER" == "q2g" || "$TIER" == "q2h" || "$TIER" == "q2c" || "$TIER" == "q2i" || "$TIER" == "q2j" || "$TIER" == "q2j2" || "$TIER" == "q2l" || "$TIER" == "ne" ]]; then PAIRED=0; fi
# Controls, opt in for every tier. `off` runs each cell again with SF++ off on the same nodes (what
# PAIRED=1 always did, and the only control the first tiers had); `noabs` runs a T2 or T7 cell again
# with nobody away, so the cost of an absence is the difference between the two. CONTROLS=off,noabs.
# A tier may set CELL_PAIRED or CELL_NOABS (0 or 1) around one cell to override this for that cell.
CONTROLS=${CONTROLS:-}
# The off control is shared by every arm of one seed and world. A tier may set CONTROL_KEY around
# its cells to name that world itself; otherwise the scenario, preset, seed, tag and the
# non-transport options name it, so dm and broadcast arms of one cell share one control.
CONTROL_KEY=${CONTROL_KEY:-}
WANT_NOABS=0
case ",${CONTROLS// /,}," in *,off,*) PAIRED=1;; esac
case ",${CONTROLS// /,}," in *,noabs,*) WANT_NOABS=1;; esac
D18_SEEDS=${D18_SEEDS:-"1 2 3 4 5"}
UK_MESH_REGION_SEEDS=${UK_MESH_REGION_SEEDS:-"1 2 3 4 5"}
# The observed world (MODEL.md section 3); a largest-component world needs a schedule built for it,
# so both replays default to the v4 one (no non-unique schedule exists for it).
UK_MESH_REGION_TOPOLOGY=${UK_MESH_REGION_TOPOLOGY:-/home/user/mesh-corpus/uk-mesh-region/derived/topology-uk-mesh-region-observed-v4.json}
UK_MESH_REGION_REPLAY=${UK_MESH_REGION_REPLAY:-/home/user/mesh-corpus/uk-mesh-region/derived/same-day/observed-v4/eastcoast-mesh-replay-busiest24h-unique.csv}
UK_MESH_REGION_REPLAY_UNIQUE=${UK_MESH_REGION_REPLAY_UNIQUE:-/home/user/mesh-corpus/uk-mesh-region/derived/same-day/observed-v4/eastcoast-mesh-replay-busiest24h-unique.csv}
RET_SEEDS=${RET_SEEDS:-"1 2 3 4 5"}
RETRY_SEEDS=${RETRY_SEEDS:-"1 2 3 4 5"}
Q2D_SEEDS=${Q2D_SEEDS:-"1 2 3 4 5"}
Q2E_SEEDS=${Q2E_SEEDS:-"1 2 3 4 5"}
Q2F_SEEDS=${Q2F_SEEDS:-"1 2 3 4 5"}
Q2G_SEEDS=${Q2G_SEEDS:-"1 2 3 4 5"}
Q2H_SEEDS=${Q2H_SEEDS:-"1 2 3 4 5"}
Q2C_SEEDS=${Q2C_SEEDS:-"1 2 3 4 5"}
Q2I_SEEDS=${Q2I_SEEDS:-"1 2 3 4 5"}
Q2J_SEEDS=${Q2J_SEEDS:-"1 2 3 4 5"}
Q2J2_SEEDS=${Q2J2_SEEDS:-"1 2 3"}
if [[ "$SMOKE" == "1" ]]; then Q2L_SEEDS=${Q2L_SEEDS:-1}; else Q2L_SEEDS=${Q2L_SEEDS:-"1 2 3"}; fi
Q2L_CSV=${Q2L_CSV:-/home/user/mesh-corpus/uk-mesh-region/derived/eastcoast-mesh-replay-full.csv}
# The Q2e mesh strings, shared verbatim by Q2f so the B/W arms run on the same shape.
Q2E_BASE="--cadence production --behind 1 --hours 12 --return-after-h 1 --preload-buckets 8 --change-adverts --servers 4 --coordination leaderless --object-time stamped --retention-hours 48 --window-hours 24 --window-margin-s 300"
Q2E_FULL="--topology uniform --area 10 --min-dist 1"
Q2E_LINE="--topology line --servers 2 --extra-loss 0.05"
Q2J_BASE="--cadence production --preload-buckets 8 --change-adverts --servers 4 --coordination leaderless --object-time stamped --window-margin-s 300 --retention-rows 0 --advert-arm W --advert-window-capacity adaptive --item-dedupe --elapsed-windows"
Q2J_FULL="--topology uniform --area 10 --min-dist 1"
Q2J_LINE3="--topology line --servers 3 --extra-loss 0.05"
Q2J2_BASE="--cadence production --advert-interval-s 300 --change-adverts --servers 4 --coordination leaderless --object-time stamped --window-margin-s 300 --retention-rows 0 --advert-arm W --advert-window-capacity adaptive --item-dedupe --elapsed-windows --stamp-noise-s 300"
Q2J2_FULL="--topology uniform --area 10 --min-dist 1"
Q2J2_LINE3="--topology line --servers 3 --extra-loss 0.05"
D18_PRESET=${D18_PRESET:-SHORT_FAST}
# Measured on this shape: a short T2/T16/T7-2h cell is ~2 s, a T7 24 h cell ~22 s (enum).
MEAN_SHORT_S=${MEAN_SHORT_S:-2}
MEAN_LONG_S=${MEAN_LONG_S:-22}
if [[ "$TIER" != "1" && "$TIER" != "2" && "$TIER" != "all" && "$TIER" != "calibration" && "$TIER" != "d18" && "$TIER" != "retention" && "$TIER" != "retry" && "$TIER" != "q2d" && "$TIER" != "q2e" && "$TIER" != "q2f" && "$TIER" != "q2g" && "$TIER" != "q2h" && "$TIER" != "q2c" && "$TIER" != "q2i" && "$TIER" != "q2j" && "$TIER" != "q2j2" && "$TIER" != "q2l" && "$TIER" != "ne" ]]; then
    echo "TIER must be 1, 2, all, calibration, d18, retention, retry, q2d, q2e, q2f, q2g, q2h, q2c, q2i, q2j, q2j2, q2l or ne" >&2
    exit 2
fi
if [[ "$SMOKE" == "1" ]]; then
    if [[ -n "$(git -C "$ROOT" status --porcelain)" ]]; then
        echo "smoke refuses a dirty tree: commit or use a frozen worktree" >&2
        exit 1
    fi
    OUT=${OUT:-/home/user/Meshtasticatom-sim-results/d1-arms-smoke-$SHORT_SHA}
    SEEDS=1
    PRESETS=SHORT_FAST
    EXTRA_SEEDS=""
    SMOKE_HOURS=${SMOKE_HOURS:-0.1}
    SMOKE_FLAG="--hours $SMOKE_HOURS"
else
    OUT=${OUT:-/home/user/Meshtasticatom-sim-results/d1-arms-$SHORT_SHA}
    SEEDS=${SEEDS:-"1 2 3 4 5 6 7 8 9 10"}
    PRESETS=${PRESETS:-"SHORT_FAST MEDIUM_SLOW"}
    EXTRA_SEEDS=${EXTRA_SEEDS:-"11 12 13 14 15 16 17 18 19 20"}
    SMOKE_FLAG=""
fi
FAILURES="$OUT/failures.log"
ARMS=${ARMS:-"sketch detector enum chain coded"}
LOCK="$OUT/.claims"
if [[ -z "${DUP_MIN_HOURS:-}" ]]; then
    if [[ "$SMOKE" == "1" ]]; then DUP_MIN_HOURS=0; else DUP_MIN_HOURS=1; fi
fi
COUNT_ONLY=${COUNT_ONLY:-0}
ESTIMATE_ONLY=${ESTIMATE_ONLY:-0}
EST_CELLS=0
EST_SHORT=0
EST_LONG=0

mkdir -p "$OUT" "$LOCK"
# The stamp covers the built oracle, so build it before the first stamp and manifest write.
if ! (cd "$ROOT" && "$PY" -m sfpp.native_sketch --build); then
    if [[ "$ALLOW_PYTHON_DECODER" != "1" ]]; then
        echo "the native decoder did not build; set ALLOW_PYTHON_DECODER=1 to run the slow one" >&2
        exit 1
    fi
    echo "native decoder unavailable; running the Python transcription" >&2
fi
MANIFEST="$OUT/manifest.json"
export SFPP_CAMPAIGN_MANIFEST="$MANIFEST"
if [[ -e "$MANIFEST" ]]; then
    if ! (cd "$ROOT" && "$PY" -m sfpp.stamp --root "$ROOT" --check "$MANIFEST" >/dev/null); then
        echo "refusing to continue: the tree's code stamp differs from $MANIFEST" >&2
        exit 1
    fi
else
    (cd "$ROOT" && "$PY" -m sfpp.stamp --root "$ROOT" --write "$MANIFEST" >/dev/null)
fi

CELL_TIMEOUT_S=${CELL_TIMEOUT_S:-7200}
VERIFY=${VERIFY:-0}
VERIFY_EXPECTED=0
VERIFY_MISSING=0
VERIFY_FAILED=0

_claim() {
    if [[ -e "$OUT/.stamp-mismatch" ]]; then
        return 1
    fi
    "$PY" -m sfpp.runner claim --lock "$1" --out "$2" --token "$3" --timeout "$CELL_TIMEOUT_S"
}

_release() {
    "$PY" -m sfpp.runner release --lock "$1" --token "$2" >/dev/null 2>&1 || true
}

_failed_in_log() {
    grep -Fq "$(printf '\t%s\t' "$1")" "$FAILURES" 2>/dev/null
}

_valid_result() {
    "$PY" -m sfpp.runner valid --path "$1" >/dev/null 2>&1
}

_check_one() {
    local name="$1"; local path="$2"
    VERIFY_EXPECTED=$((VERIFY_EXPECTED + 1))
    printf '%s\n' "$name" >> "$EXPECTED_FILE"
    if [[ -s "$path" ]]; then
        if _valid_result "$path"; then return 0; fi
        echo "FAILED  $name (invalid result)"
        VERIFY_FAILED=$((VERIFY_FAILED + 1))
        return 0
    fi
    if _failed_in_log "$name"; then
        echo "FAILED  $name"
        VERIFY_FAILED=$((VERIFY_FAILED + 1))
    else
        echo "MISSING $name"
        VERIFY_MISSING=$((VERIFY_MISSING + 1))
    fi
}

_control_name() {
    local scenario="$1"; local preset="$2"; local seed="$3"; local tag="$4"; local extra="$5"
    if [[ -n "${CONTROL_KEY:-}" ]]; then printf '%s' "$CONTROL_KEY"; return; fi
    local sanitized extra_hash
    sanitized=$(printf '%s' "$extra" | sed -E 's/--provide-transport([ =][^ ]+)?//g')
    extra_hash=$(printf '%s' "$sanitized" | sha1sum | cut -c1-8)
    printf '%s__%s__s%02d__%s__%s' "$scenario" "$preset" "$seed" "$tag" "$extra_hash"
}

_verify_cell() {
    local name="$1"; local out="$2"; local world="$3"; local off="$4"
    local paired="${CELL_PAIRED-$PAIRED}" noabs="${CELL_NOABS-$WANT_NOABS}"
    _check_one "$name" "$out"
    if [[ "$paired" == "1" ]]; then _check_one "$world-off" "$off"; fi
    if [[ "$noabs" == "1" && ( "$name" == T2__* || "$name" == T7__* ) ]]; then
        _check_one "$name-noabs" "${out%.json}-noabs.json"
    fi
}

run() {
    local scenario="$1"; shift
    local arm="$1"; shift
    local preset="$1"; shift
    local seed="$1"; shift
    local tag="$1"; shift
    local extra="$*"
    local name
    name=$(printf '%s__%s__%s__s%02d__%s' "$scenario" "$arm" "$preset" "$seed" "$tag")
    local out="$OUT/$name.json"
    local world
    world=$(_control_name "$scenario" "$preset" "$seed" "$tag" "$extra")
    local off="$OUT/$world-off.json"
    local paired="${CELL_PAIRED-$PAIRED}" noabs="${CELL_NOABS-$WANT_NOABS}"
    [[ "$scenario" == "T2" || "$scenario" == "T7" ]] || noabs=0
    local noabs_out="$OUT/$name-noabs.json"
    if [[ "$VERIFY" == "1" ]]; then
        _verify_cell "$name" "$out" "$world" "$off"
        return 0
    fi
    if [[ "$COUNT_ONLY" == "1" ]]; then
        EST_CELLS=$((EST_CELLS + 1))
        if [[ "$TIER" == "q2j2" ]]; then
            # Every q2j2 cell runs at least 12 h; the runtime estimator's 24/96 h class would
            # undercount them.
            EST_LONG=$((EST_LONG + 2))
        elif [[ "$extra" == *"--hours 24"* || "$extra" == *"--hours 96"* ]]; then
            EST_LONG=$((EST_LONG + 2))
        else
            EST_SHORT=$((EST_SHORT + 2))
        fi
        return 0
    fi
    if [[ -s "$out" && ( "$paired" == "1" || "$noabs" == "1" ) ]]; then
        local missing=0
        if [[ "$paired" == "1" && ! -s "$off" ]]; then
            missing=1
            echo "run  $world-off"
            _off_cell "$scenario" "$arm" "$preset" "$seed" "$world" "$out" "$off" "$extra" &
            _throttle
        fi
        if [[ "$noabs" == "1" && ! -s "$noabs_out" ]]; then
            missing=1
            echo "run  $name-noabs"
            _noabs_cell "$scenario" "$arm" "$preset" "$seed" "$name" "$out" "$noabs_out" "$extra" &
            _throttle
        fi
        if [[ "$missing" == "0" ]]; then
            echo "skip $name (exists)"
        fi
        return 0
    fi
    if [[ -s "$out" ]]; then
        echo "skip $name (exists)"
        return 0
    fi
    echo "run  $name"
    _cell "$scenario" "$arm" "$preset" "$seed" "$name" "$out" "$off" "$world" "$extra" &
    _throttle
}

_throttle() {
    while (( $(jobs -rp | wc -l) >= PARALLEL )); do
        wait -n || true
    done
}

_install_traps() {
    local lock="$1"; local token="$2"; local tmpdir="$3"; local unit="$4"
    trap "_release '$lock' '$token'; rm -rf '$tmpdir'" EXIT
    trap "_release '$lock' '$token'; systemctl --user stop '$unit' 2>/dev/null || true; kill \"\$RUNNER_PID\" 2>/dev/null || true; rm -rf '$tmpdir'; exit 130" INT TERM
}

_run_scoped() {
    local unit="$1"; shift
    RUNNER_PID=""
    systemd-run --user --scope -q --unit="$unit" \
        -p MemoryMax=1500M -p MemorySwapMax=512M -p RuntimeMaxSec="$CELL_TIMEOUT_S" \
        --setenv=TMPDIR="$TMPDIR_CELL" \
        nice -n 10 "$@" &
    RUNNER_PID=$!
    local status=0
    wait "$RUNNER_PID" || status=$?
    RUNNER_PID=""
    return $status
}

_cell() {
    local scenario="$1"; local arm="$2"; local preset="$3"; local seed="$4"
    local name="$5"; local out="$6"; local off="$7"; local world="$8"; local extra="$9"
    local token="$BASHPID"
    if ! _claim "$LOCK/$name" "$out" "$token"; then
        echo "skip $name (claimed)"
        return 0
    fi
    local tmpdir="$OUT/.tmp/$name"
    local unit="sfpp-$name-$token"
    TMPDIR_CELL="$tmpdir"
    mkdir -p "$tmpdir"
    _install_traps "$LOCK/$name" "$token" "$tmpdir" "$unit"
    local dirty_flag=""
    if [[ "${ALLOW_DIRTY:-0}" == "1" ]]; then
        dirty_flag="--allow-dirty"
    fi
    local decoder_flag=""
    if [[ "$ALLOW_PYTHON_DECODER" == "1" ]]; then
        decoder_flag="--allow-python-decoder"
    fi
    local status=0
    set +e
    _run_scoped "$unit" bash -c \
        "cd '$ROOT' && exec timeout -k 30 '$CELL_TIMEOUT_S' '$PY' -m sfpp.bench --scenario '$scenario' --arm '$arm' --preset '$preset' --seed $seed --out '$out' $extra $SMOKE_FLAG $dirty_flag $decoder_flag"
    status=$?
    set -e
    _release "$LOCK/$name" "$token"
    rm -rf "$tmpdir"
    if [[ $status -eq 75 ]]; then
        echo "invalid run: code stamp changed during $name; stopping the campaign" >&2
        touch "$OUT/.stamp-mismatch"
        exit 75
    fi
    if [[ $status -ne 0 ]]; then
        printf '%s\t%s\tstatus=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$name" "$status" \
            >> "$FAILURES"
        echo "FAIL $name (status $status; logged to $FAILURES)"
        return 0
    fi
    local paired="${CELL_PAIRED-$PAIRED}" noabs="${CELL_NOABS-$WANT_NOABS}"
    [[ "$scenario" == "T2" || "$scenario" == "T7" ]] || noabs=0
    if [[ "$paired" == "1" ]]; then
        _off_cell "$scenario" "$arm" "$preset" "$seed" "$world" "$out" "$off" "$extra"
    fi
    if [[ "$noabs" == "1" ]]; then
        _noabs_cell "$scenario" "$arm" "$preset" "$seed" "$name" "$out" "${out%.json}-noabs.json" "$extra"
    fi
}

_off_cell() {
    local scenario="$1"; local arm="$2"; local preset="$3"; local seed="$4"
    local world="$5"; local out="$6"; local off="$7"; local extra="$8"
    if [[ -s "$off" ]]; then echo "skip $world-off (exists)"; return 0; fi
    local token="$BASHPID"
    if ! _claim "$LOCK/$world-off" "$off" "$token"; then
        echo "skip $world-off (claimed)"
        return 0
    fi
    local tmpdir="$OUT/.tmp/$world-off"
    local unit="sfpp-$world-off-$token"
    TMPDIR_CELL="$tmpdir"
    mkdir -p "$tmpdir"
    _install_traps "$LOCK/$world-off" "$token" "$tmpdir" "$unit"
    local dirty_flag=""
    if [[ "${ALLOW_DIRTY:-0}" == "1" ]]; then
        dirty_flag="--allow-dirty"
    fi
    local decoder_flag=""
    if [[ "$ALLOW_PYTHON_DECODER" == "1" ]]; then
        decoder_flag="--allow-python-decoder"
    fi
    echo "run  $world-off"
    set +e
    _run_scoped "$unit" bash -c \
        "cd '$ROOT' && exec timeout -k 30 '$CELL_TIMEOUT_S' '$PY' -m sfpp.bench --scenario '$scenario' --arm '$arm' --preset '$preset' --seed $seed --out '$off' $extra --baseline --roles-from '$out' $SMOKE_FLAG $dirty_flag $decoder_flag"
    local status=$?
    set -e
    _release "$LOCK/$world-off" "$token"
    rm -rf "$tmpdir"
    if [[ $status -ne 0 ]]; then
        printf '%s\t%s-off\tstatus=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$world" "$status" \
            >> "$FAILURES"
        echo "FAIL $world-off (status $status; logged to $FAILURES)"
    fi
}

tier1_cells() {
    local preset="$1"; local seed="$2"
    # M13 at the production 60-minute interval, several archive targets.
    for n in 1 5 20; do
        for arm in $ARMS; do
            run T2 "$arm" "$preset" "$seed" "n$n-prod" \
                "--n $n --cadence production --behind 8 --hours 12 --preload-buckets 8"
        done
    done
    for arm in $ARMS; do
        run T6 "$arm" "$preset" "$seed" "n20-prod" \
            "--n 20 --cadence production --behind 8 --hours 12 --preload-buckets 8"
    done
    # Stage 8f x 8g, and the T7 24 h D19 pairs.
    for arm in sketch detector enum; do
        for rotation in round-robin 8f; do
            for busy in firmware 8g; do
                run T2 "$arm" "$preset" "$seed" "n20-prod-$rotation-$busy" \
                    "--n 20 --cadence production --behind 8 --hours 12 --preload-buckets 8 \
                     --advert-rotation $rotation --busy-adverts $busy --preload-buckets 8"
                run T7 "$arm" "$preset" "$seed" "24h-$rotation-$busy" \
                    "--hours 24 --cadence production --preload-buckets 8 \
                     --advert-rotation $rotation --busy-adverts $busy --preload-buckets 8"
            done
        done
    done
    for arm in $ARMS; do
        run T7 "$arm" "$preset" "$seed" "24h" "--hours 24 --preload-buckets 8"
    done
    # D18: content/time schemes, capacity sweep and absent busiest.
    for arm in sketch detector enum coded; do
        for scheme in content time; do
            run T2 "$arm" "$preset" "$seed" "n20-$scheme" "--n 20 --bucket-mode $scheme"
        done
    done
    for scheme in local content time; do
        for cap in 4 16 50; do
            run T2 enum "$preset" "$seed" "n20-$scheme-c$cap" \
                "--n 20 --bucket-mode $scheme --capacity $cap"
        done
    done
    for arm in sketch detector enum coded; do
        for scheme in local content time; do
            run T2 "$arm" "$preset" "$seed" "n20-$scheme-absent" \
                "--n 20 --bucket-mode $scheme --absent-busiest"
        done
    done
    # T17/M14 per transport.
    for arm in sketch detector enum coded; do
        for transport in dm broadcast; do
            run T17 "$arm" "$preset" "$seed" "n20-$transport" \
                "--n 20 --provide-transport $transport"
        done
    done
}

tier2_cells() {
    local preset="$1"; local seed="$2"
    for arm in $ARMS; do
        run T2 "$arm" "$preset" "$seed" "n20-bench" "--n 20 --cadence bench --behind 8"
        run T16 "$arm" "$preset" "$seed" "k5" "--k 5"
        run T7 "$arm" "$preset" "$seed" "2h" "--hours 2"
    done
    for arm in sketch detector enum coded; do
        run T2 "$arm" "$preset" "$seed" "n20-oracle" "--n 20 --coordination authority"
        run T6 "$arm" "$preset" "$seed" "n20-oracle" "--n 20 --coordination authority"
        run T16 "$arm" "$preset" "$seed" "k5-oracle" "--k 5 --coordination authority"
        run T7 "$arm" "$preset" "$seed" "2h-oracle" "--hours 2 --coordination authority"
    done
    for arm in sketch detector enum; do
        run T2 "$arm" "$preset" "$seed" "n20-salt" "--n 20 --short-id-salt per-advert"
        run T2 "$arm" "$preset" "$seed" "n20-salt-ground" \
            "--n 20 --short-id-salt per-advert --ground-collision"
    done
    for size in 16 32 64; do
        run T2 sketch "$preset" "$seed" "n20-w$size" \
            "--n 20 --bucket-mode window --window-size $size"
    done
    for arm in sketch detector enum; do
        run T2 "$arm" "$preset" "$seed" "n20-scratchoff" "--n 20 --scratch-promotion off"
    done
    for arm in sketch detector enum; do
        for behind in 1 2 4 8; do
            run T2 "$arm" "$preset" "$seed" "n20-pb$behind" \
                "--n 20 --provide-transport broadcast --behind $behind --cadence bench"
        done
    done
}

tier1_extra_cells() {
    local preset="$1"; local seed="$2"
    for n in 1 5 20; do
        for arm in $ARMS; do
            run T2 "$arm" "$preset" "$seed" "n$n-prod" \
                "--n $n --cadence production --behind 8 --hours 12 --preload-buckets 8"
        done
    done
    for arm in $ARMS; do
        run T6 "$arm" "$preset" "$seed" "n20-prod" \
            "--n 20 --cadence production --behind 8 --hours 12 --preload-buckets 8"
    done
    for arm in sketch detector enum; do
        for rotation in round-robin 8f; do
            for busy in firmware 8g; do
                run T2 "$arm" "$preset" "$seed" "n20-prod-$rotation-$busy" \
                    "--n 20 --cadence production --behind 8 --hours 12 --preload-buckets 8 \
                     --advert-rotation $rotation --busy-adverts $busy --preload-buckets 8"
                run T7 "$arm" "$preset" "$seed" "24h-$rotation-$busy" \
                    "--hours 24 --cadence production --preload-buckets 8 \
                     --advert-rotation $rotation --busy-adverts $busy --preload-buckets 8"
            done
        done
    done
    for arm in sketch detector enum coded; do
        for transport in dm broadcast; do
            run T17 "$arm" "$preset" "$seed" "n20-$transport" \
                "--n 20 --provide-transport $transport"
        done
    done
}

d18_cells() {
    local preset="$1"; local seed="$2"
    local base="--n 20 --cadence production --behind 8 --hours 12 --preload-buckets 8 --change-adverts --servers 4 --coordination leaderless"
    local line="--n 20 --cadence production --behind 1 --hours 12 --preload-buckets 8 --change-adverts --servers 2 --coordination leaderless --topology line --extra-loss 0.05"
    for mode in global local content time; do
        run T2 enum "$preset" "$seed" "d18-$mode-line" \
            "$line --bucket-mode $mode"
        run T2 enum "$preset" "$seed" "d18-$mode-clean" \
            "$base --bucket-mode $mode"
        run T2 enum "$preset" "$seed" "d18-$mode-loss5" \
            "$base --bucket-mode $mode --extra-loss 0.05"
        run T2 enum "$preset" "$seed" "d18-$mode-absent" \
            "$base --bucket-mode $mode --absent-busiest"
        if [[ "$mode" == "time" ]]; then
            run T2 enum "$preset" "$seed" "d18-time-clean60" \
                "$base --n 60 --bucket-mode time"
            run T2 enum "$preset" "$seed" "d18-time-skew60" \
                "$base --n 60 --bucket-mode time --clock-skew-ms 600000"
        fi
    done
    for mode in global local content time; do
        for cond in clean loss5; do
            extra=""
            if [[ "$cond" == "loss5" ]]; then extra="--extra-loss 0.05"; fi
            run T7 enum "$preset" "$seed" "d18-t7-$mode-$cond" \
                "--hours 2 --bench-load --preload-buckets 8 --change-adverts --bucket-mode $mode --coordination leaderless $extra"
        done
        if [[ "$mode" == "time" ]]; then
            run T7 enum "$preset" "$seed" "d18-t7-$mode-skew" \
                "--hours 2 --bench-load --preload-buckets 8 --change-adverts --bucket-mode $mode --clock-skew-ms 600000 --coordination leaderless"
        else
            run T7 enum "$preset" "$seed" "d18-t7-$mode-reorder" \
                "--hours 2 --bench-load --preload-buckets 8 --change-adverts --bucket-mode $mode --reorder-ms 5000 --coordination leaderless"
        fi
        run T7 enum "$preset" "$seed" "d18-t7-$mode-absent" \
            "--hours 2 --bench-load --preload-buckets 8 --change-adverts --bucket-mode $mode --servers 4 --absent-busiest --coordination leaderless"
        run T7 enum "$preset" "$seed" "d18-fill-24h-$mode" \
            "--hours 24 --preload-buckets 8 --change-adverts --bucket-mode $mode --coordination leaderless"
    done
    run T2 enum "$preset" "$seed" "d18-content-broadcast" \
        "$base --bucket-mode content --provide-transport broadcast"
    for mode in local content; do
        run T2 enum "$preset" "$seed" "d18-$mode-sketch-off" \
            "$base --bucket-mode $mode --no-enum-advert-sketch"
        run T7 enum "$preset" "$seed" "d18-t7-$mode-sketch-off" \
            "--hours 2 --bench-load --preload-buckets 8 --change-adverts --bucket-mode $mode --no-enum-advert-sketch --coordination leaderless"
    done
}

q2c_cells() {
    local preset="$1"; local seed="$2"
    local wdd="--advert-arm W --advert-window-capacity adaptive --item-dedupe --provide-transport broadcast"
    local t2="$Q2E_BASE"
    local t7="--hours 2 --bench-load --preload-buckets 8 --change-adverts --servers 4 --coordination leaderless --object-time stamped --retention-hours 48 --window-hours 24 --window-margin-s 300"
    local t17="--n 20 --hours 2 --servers 4 --coordination leaderless --object-time stamped --retention-hours 48 --window-hours 24 --window-margin-s 300"
    local configs="active:0:0 passive50:50:0 passivemost:most:0 hybrid50h1:50:1 hybrid50h4:50:4 hybridmosth1:most:1 hybridmosth4:most:4"
    for spec in $configs; do
        local name=${spec%%:*}; local rest=${spec#*:}; local share=${rest%%:*}; local hold=${rest##*:}
        local flags="--passive-share $share"
        if [[ "$hold" != "0" ]]; then flags="$flags --holdoff-adverts $hold"; fi
        run T2 enum "$preset" "$seed" "q2c-$name-t2-full" \
            "--n 20 $t2 $Q2E_FULL $wdd $flags"
        run T2 enum "$preset" "$seed" "q2c-$name-t2-line" \
            "--n 20 $t2 $Q2E_LINE $wdd $flags"
        run T7 enum "$preset" "$seed" "q2c-$name-t7-full" \
            "$t7 $Q2E_FULL $wdd $flags"
        run T7 enum "$preset" "$seed" "q2c-$name-t7-line" \
            "$t7 $Q2E_LINE $wdd $flags"
        run T17 enum "$preset" "$seed" "q2c-$name-t17" \
            "$t17 $Q2E_FULL $wdd $flags"
    done
}

q2h_cells() {
    local preset="$1"; local seed="$2"
    local base="$Q2E_BASE"; local full="$Q2E_FULL"; local line="$Q2E_LINE"
    local flags="--advert-arm W --advert-window-capacity adaptive --item-dedupe"
    for n in 2 8 20 60; do
        run T2 enum "$preset" "$seed" "q2h-full-n$n-Wdd" \
            "--n $n $base $full $flags"
    done
    for n in 8 20; do
        run T2 enum "$preset" "$seed" "q2h-line-n$n-Wdd" \
            "--n $n $base $line $flags"
    done
    run T2 enum "$preset" "$seed" "q2h-skew-n20-Wdd" \
        "--n 20 $base $full --object-time rx --clock-skew-ms 600000 $flags"
}

q2i_cells() {
    local preset="$1"; local seed="$2"
    local base="$Q2E_BASE"; local full="$Q2E_FULL"; local line="$Q2E_LINE"
    local wdd="--advert-arm W --advert-window-capacity adaptive --item-dedupe"
    local wsf="$wdd --shrink-on-loss"
    for arm in Wdd Wsf; do
        local flags="$wdd"
        if [[ "$arm" == "Wsf" ]]; then flags="$wsf"; fi
        for n in 2 8 20 60; do
            run T2 enum "$preset" "$seed" "q2i-full-n$n-$arm" \
                "--n $n $base $full $flags"
        done
        for n in 8 20; do
            run T2 enum "$preset" "$seed" "q2i-line-n$n-$arm" \
                "--n $n $base $line $flags"
        done
        run T2 enum "$preset" "$seed" "q2i-skew-n20-$arm" \
            "--n 20 $base $full --object-time rx --clock-skew-ms 600000 $flags"
        for loss in 0.10 0.20; do
            local tag=${loss/./}
            run T2 enum "$preset" "$seed" "q2i-full-n20-$arm-l$tag" \
                "--n 20 $base $full $flags --extra-loss $loss"
            run T2 enum "$preset" "$seed" "q2i-full-n60-$arm-l$tag" \
                "--n 60 $base $full $flags --extra-loss $loss"
            run T2 enum "$preset" "$seed" "q2i-line-n20-$arm-l$tag" \
                "--n 20 $base $line $flags --extra-loss $loss"
        done
    done
}

q2j_cells() {
    local preset="$1"; local seed="$2"
    local base="$Q2J_BASE"; local full="$Q2J_FULL"; local line="$Q2J_LINE3"
    for arm in Wdd Wage Wage+tomb; do
        local flags=""
        case "$arm" in
            Wdd) flags="--elapsed-windows" ;;
            Wage) flags="--wage" ;;
            Wage+tomb) flags="--wage --wage-tomb" ;;
        esac
        for shape in full-n2 full-n8 full-n20 full-n60 line-n8 line-n20; do
            local mesh="$full"; local n="${shape##*-n}"
            [[ "$shape" == line-* ]] && mesh="$line"
            local parity="--window-hours 24"
            if [[ "$arm" != "Wdd" ]]; then parity="--wage-window-hours 24"; fi
            run T2 enum "$preset" "$seed" "q2j-a-$shape-$arm" \
                "--hours 12 --return-after-h 1 --n $n $base $mesh --retention-hours 48 $parity $flags"
        done
        for rw in r24 r72 mix; do
            local retention="24"
            local window="--window-hours 24"
            case "$rw" in
                r24) retention="24"; window="--window-hours 24" ;;
                r72) retention="72"; window="--window-hours 72" ;;
                mix) retention="24,48,72"; window="--window-hours 24" ;;
            esac
            if [[ "$arm" != "Wdd" ]]; then window=""; fi
            for topo in full line; do
                local mesh="$full"; [[ "$topo" == "line" ]] && mesh="$line"
                run T2 enum "$preset" "$seed" "q2j-b-$topo-n60-$rw-$arm" \
                    "--hours 96 --return-after-h 48 --n 60 $base $mesh --retention-hours $retention $window $flags"
            done
        done
        for topo in full line; do
            local mesh="$full"; local servers=""
            if [[ "$topo" == "line" ]]; then mesh="$line"; servers="--servers 4"; fi
            run T2 enum "$preset" "$seed" "q2j-c-$topo-$arm" \
                "--hours 96 --n 60 $base $mesh $servers --retention-hours 24,48,72,24 --window-hours 24 --joiner-after-h 48 --joiner-old-h 24 --joiner-past-w-h 6 --joiner-objects 64 --joiner-window-h 24 $flags"
        done
        for topo in full line; do
            local mesh="$full"; [[ "$topo" == "line" ]] && mesh="$line"
            run T2 enum "$preset" "$seed" "q2j-d-$topo-$arm" \
                "--hours 96 --return-after-h 48 --n 60 $base $mesh --retention-hours 24,48,72 --window-hours 24 --stamp-noise-s 300 $flags"
        done
    done
    for topo in full line; do
        local mesh="$full"; [[ "$topo" == "line" ]] && mesh="$line"
        for arm in Wage Wage-std; do
            local flags="--wage"
            [[ "$arm" == "Wage-std" ]] && flags="--wage --wage-standard-tiers 24,48"
            run T2 enum "$preset" "$seed" "q2j-e-$topo-$arm" \
                "--hours 96 --return-after-h 48 --n 60 $base $mesh --retention-hours 72 $flags"
        done
    done
}

q2j2_flags() {
    case "$1" in
        Wdd) printf '%s' "--elapsed-windows" ;;
        Wage) printf '%s' "--wage" ;;
        Wage+tomb) printf '%s' "--wage --wage-tomb" ;;
    esac
}

q2j2_cells() {
    local preset="$1"; local seed="$2"
    local base="$Q2J2_BASE"; local full="$Q2J2_FULL"; local line="$Q2J2_LINE3"
    local arms="Wdd Wage Wage+tomb"
    # A: six-hour early return; the whole missed corpus is inside W = 24 h.
    for arm in $arms; do
        local flags; flags=$(q2j2_flags "$arm")
        local parity=""
        [[ "$arm" != "Wdd" ]] && parity="--wage-window-hours 24"
        for topo in full line; do
            local mesh="$full"; [[ "$topo" == "line" ]] && mesh="$line"
            run T2 enum "$preset" "$seed" "q2j2-a-$topo-$arm" \
                "--hours 12 --return-at-h 6 --text-span-h 12 --n 96 $base $mesh --retention-hours 48 --window-hours 24 $parity $flags"
        done
    done
    # B: the 24 h edge, with returns just inside and just outside it.
    for arm in $arms; do
        local flags; flags=$(q2j2_flags "$arm")
        for ret in 23.5 24.5; do
            local tag=${ret/./}
            for topo in full line; do
                local mesh="$full"; [[ "$topo" == "line" ]] && mesh="$line"
                run T2 enum "$preset" "$seed" "q2j2-b-$topo-r$tag-$arm" \
                    "--hours 30 --return-at-h $ret --text-span-h 30 --n 180 $base $mesh --retention-hours 24 --window-hours 24 $flags"
            done
        done
    done
    # C: the 48 h edge under mixed retention. The target is the 48 h tier on both meshes,
    # and the 24 h tier on the full mesh, so both politeness directions are exercised.
    for arm in $arms; do
        local flags; flags=$(q2j2_flags "$arm")
        for ret in 47.5 48.5; do
            local tag=${ret/./}
            for topo in full line; do
                local mesh="$full"; [[ "$topo" == "line" ]] && mesh="$line"
                run T2 enum "$preset" "$seed" "q2j2-c-$topo-r$tag-t48-$arm" \
                    "--hours 54 --return-at-h $ret --text-span-h 54 --n 180 $base $mesh --retention-hours 24,48,72 --window-hours 24 $flags"
            done
            run T2 enum "$preset" "$seed" "q2j2-c-full-r$tag-t24-$arm" \
                "--hours 54 --return-at-h $ret --text-span-h 54 --n 180 $base $full --retention-hours 48,24,72 --window-hours 24 $flags"
        done
    done
    # D: eviction memory under a row cap, direct and broadcast delivery.
    for arm in $arms; do
        local flags; flags=$(q2j2_flags "$arm")
        for transport in dm broadcast; do
            for topo in full line; do
                local mesh="$full"; [[ "$topo" == "line" ]] && mesh="$line"
                run T2 enum "$preset" "$seed" "q2j2-d-$topo-$transport-$arm" \
                    "--hours 12 --text-span-h 12 --n 240 $base $mesh --retention-hours 24,48,72 --window-hours 24 --retention-rows 120 --tomb-margin-s 1800 --advert-interval-s 120 --provide-transport $transport $flags"
            done
        done
    done
    # E: a late joiner holding a dense band on each side of its own window edge.
    for arm in $arms; do
        local flags; flags=$(q2j2_flags "$arm")
        for topo in full line; do
            local mesh="$full"; [[ "$topo" == "line" ]] && mesh="$line"
            run T2 enum "$preset" "$seed" "q2j2-e-w24-$topo-$arm" \
                "--hours 50 --text-span-h 47.5 --n 180 $base $mesh --retention-hours 24,48,72 --window-hours 24 --joiner-after-h 47.5 --joiner-window-h 24 --joiner-retention-h 48 --joiner-edge-h 1 --joiner-old-h 24 --joiner-past-w-h 1 --joiner-objects 48 $flags"
            run T2 enum "$preset" "$seed" "q2j2-e-w48-$topo-$arm" \
                "--hours 52 --text-span-h 49 --n 180 $base $mesh --retention-hours 24,48,72 --window-hours 24 --joiner-after-h 49 --joiner-window-h 48 --joiner-retention-h 72 --joiner-edge-h 1 --joiner-old-h 48 --joiner-past-w-h 1 --joiner-objects 48 $flags"
        done
    done
}

q2l_cells() {
    local preset="$1"; local seed="$2"
    local full="$Q2E_FULL"; local line="$Q2E_LINE"
    local region=""
    if [[ "$preset" == "NARROW_SLOW" ]]; then region="--region EU_N_868"; fi
    # The replay lengths make the body lever bite; the window bucket keeps the whole differing set
    # in one listing, so the ID levers and the sketch-overflow fallback both run. The second
    # absence is the late repair, after the first catch-up.
    local base="$Q2E_BASE --behind 0 --hours 16 --preload-buckets 0 --bucket-mode window --window-size 64 --second-absence-after-h 10 --second-absence-hours 1 --second-n 20 --text-lengths-csv $Q2L_CSV $region"
    for loss in none sim steep; do
        for mesh in full line; do
            local geom="$full"; [[ "$mesh" == "line" ]] && geom="$line"
            for body in 168 128 96 64; do
                run T2 enum "$preset" "$seed" "q2l-$loss-$mesh-b$body-i40" \
                    "--n 60 $base $geom --length-loss-model $loss --frame-body-max $body --frame-ids-per-listing 40 --frame-ids-per-request 40"
            done
            for ids in 20 10; do
                run T2 enum "$preset" "$seed" "q2l-$loss-$mesh-b168-i$ids" \
                    "--n 60 $base $geom --length-loss-model $loss --frame-body-max 168 --frame-ids-per-listing $ids --frame-ids-per-request $ids"
            done
            if [[ "$preset" == "NARROW_SLOW" && "$loss" == "steep" ]]; then
                for body in 128 96 64; do
                    for ids in 20 10; do
                        run T2 enum "$preset" "$seed" "q2l-$loss-$mesh-b$body-i$ids" \
                            "--n 60 $base $geom --length-loss-model $loss --frame-body-max $body --frame-ids-per-listing $ids --frame-ids-per-request $ids"
                    done
                done
            fi
        done
    done
}

q2g_cells() {
    local preset="$1"; local seed="$2"
    local base="$Q2E_BASE"; local full="$Q2E_FULL"; local line="$Q2E_LINE"
    for arm in W48 Wad; do
        local flags="--advert-arm W --advert-window-capacity 48"
        if [[ "$arm" == "Wad" ]]; then
            flags="--advert-arm W --advert-window-capacity adaptive"
        fi
        for n in 2 8 20 60; do
            run T2 enum "$preset" "$seed" "q2g-full-n$n-$arm" \
                "--n $n $base $full $flags"
        done
        for n in 8 20; do
            run T2 enum "$preset" "$seed" "q2g-line-n$n-$arm" \
                "--n $n $base $line $flags"
        done
        run T2 enum "$preset" "$seed" "q2g-skew-n20-$arm" \
            "--n 20 $base $full --object-time rx --clock-skew-ms 600000 $flags"
    done
}

q2f_cells() {
    local preset="$1"; local seed="$2"
    local base="$Q2E_BASE"; local full="$Q2E_FULL"; local line="$Q2E_LINE"
    [[ "$base" == "$Q2E_BASE" && "$full" == "$Q2E_FULL" && "$line" == "$Q2E_LINE" ]] || { echo "q2f base/full/line differ from q2e" >&2; exit 1; }
    for arm in B W; do
        local flags="--advert-arm $arm"
        for n in 2 8 20 60; do
            run T2 enum "$preset" "$seed" "q2f-full-n$n-$arm" \
                "--n $n $base $full $flags"
        done
        for n in 8 20; do
            run T2 enum "$preset" "$seed" "q2f-line-n$n-$arm" \
                "--n $n $base $line $flags"
        done
    done
    for arm in B W; do
        run T2 enum "$preset" "$seed" "q2f-skew-n20-$arm" \
            "--n 20 $base $full --object-time rx --clock-skew-ms 600000 --advert-arm $arm"
    done
}

q2e_cells() {
    local preset="$1"; local seed="$2"
    local base="$Q2E_BASE"; local full="$Q2E_FULL"; local line="$Q2E_LINE"
    for arm in off q2d rA32 rAad rBad; do
        local flags=""
        case "$arm" in
            q2d) flags="--window-summary directed" ;;
            rA32) flags="--range-arm A --range-capacity 32" ;;
            rAad) flags="--range-arm A --range-capacity adaptive" ;;
            rBad) flags="--range-arm B --range-capacity adaptive" ;;
        esac
        for n in 2 8 20 60; do
            run T2 enum "$preset" "$seed" "q2e-full-n$n-$arm" \
                "--n $n $base $full $flags"
        done
        for n in 8 20; do
            run T2 enum "$preset" "$seed" "q2e-line-n$n-$arm" \
                "--n $n $base $line $flags"
        done
    done
    run T2 enum "$preset" "$seed" "q2e-bystander-full-n20" \
        "--n 20 $base $full --behind 2 --range-arm A --range-capacity adaptive --passive-bystander 1"
    for arm in off rAad rBad; do
        local flags=""
        case "$arm" in
            rAad) flags="--range-arm A --range-capacity adaptive" ;;
            rBad) flags="--range-arm B --range-capacity adaptive" ;;
        esac
        run T2 enum "$preset" "$seed" "q2e-skew-n20-$arm" \
            "--n 20 $base $full --object-time rx --clock-skew-ms 600000 $flags"
    done
}

q2d_cells() {
    local preset="$1"; local seed="$2"
    local base="--n 20 --cadence production --behind 8 --hours 12 --preload-buckets 8 --change-adverts --servers 4 --coordination leaderless --window-hours 24 --window-margin-s 300"
    local line="--n 20 --cadence production --behind 1 --hours 12 --preload-buckets 8 --change-adverts --servers 2 --coordination leaderless --window-hours 24 --window-margin-s 300 --topology line --extra-loss 0.05"
    for arm in off directed broadcast; do
        local ws=""
        if [[ "$arm" != "off" ]]; then ws="--window-summary $arm"; fi
        run T2 enum "$preset" "$seed" "q2d-content-line-$arm" \
            "$line --bucket-mode content $ws"
        run T2 enum "$preset" "$seed" "q2d-content-sketch-off-$arm" \
            "$base --no-enum-advert-sketch --bucket-mode content $ws"
        run T2 enum "$preset" "$seed" "q2d-time-clean60-$arm" \
            "$base --n 60 --bucket-mode time $ws"
        run T2 enum "$preset" "$seed" "q2d-time-skew60-$arm" \
            "$base --n 60 --bucket-mode time --clock-skew-ms 600000 $ws"
    done
    local t7="--hours 48 --bench-load --preload-buckets 8 --change-adverts --window-hours 24 --window-margin-s 300 --coordination leaderless --bucket-mode content --object-time stamped --retention-hours 48 --no-outages --servers 3"
    for topo in full line; do
        local topoarg=""
        if [[ "$topo" == "line" ]]; then topoarg="--topology line"; fi
        for arm in off directed broadcast; do
            local ws=""
            if [[ "$arm" != "off" ]]; then ws="--window-summary $arm"; fi
            run T7 enum "$preset" "$seed" "q2d-t7-$topo-$arm" "$t7 $topoarg $ws"
        done
    done
    for topo in full line; do
        local topoarg="--topology uniform --area 10 --min-dist 1"
        if [[ "$topo" == "line" ]]; then topoarg="--topology line"; fi
        for group in content-line content-sketch-off time-clean60 time-skew60; do
            local group_arg=""
            case "$group" in
                content-line) group_arg="$line --bucket-mode content" ;;
                content-sketch-off) group_arg="$base --no-enum-advert-sketch --bucket-mode content" ;;
                time-clean60) group_arg="$base --n 60 --bucket-mode time" ;;
                time-skew60) group_arg="$base --n 60 --bucket-mode time --clock-skew-ms 600000" ;;
            esac
            if [[ "$group" == "content-line" && "$topo" == "full" ]]; then
                group_arg="$base --bucket-mode content"
            fi
            run T2 enum "$preset" "$seed" "q2d-passive-$topo-$group" \
                "$group_arg $topoarg --window-summary broadcast --listen-only-archives 1 --provide-transport broadcast"
        done
    done
}

retry_cells() {
    local preset="$1"; local seed="$2"
    local base="--n 20 --cadence production --behind 8 --hours 12 --preload-buckets 8 --change-adverts --servers 4 --coordination leaderless --window-hours 24"
    for flag in off on; do
        local retry=""
        if [[ "$flag" == "on" ]]; then retry="--pull-retry"; fi
        run T2 enum "$preset" "$seed" "retry-content-line-$flag" \
            "$base --topology line --extra-loss 0.05 --bucket-mode content $retry"
        run T2 enum "$preset" "$seed" "retry-content-sketch-off-$flag" \
            "$base --no-enum-advert-sketch --bucket-mode content $retry"
        run T2 enum "$preset" "$seed" "retry-time-clean60-$flag" \
            "$base --n 60 --bucket-mode time $retry"
        run T2 enum "$preset" "$seed" "retry-time-skew60-$flag" \
            "$base --n 60 --bucket-mode time --clock-skew-ms 600000 $retry"
    done
}

retention_cells() {
    local preset="$1"; local seed="$2"
    local t7="--hours 48 --bench-load --preload-buckets 8 --change-adverts --window-hours 24 --window-margin-s 300 --coordination leaderless"
    for mode in content time; do
        for ret in 24 48 72 24,48,72; do
            local tag=$(printf '%s' "$ret" | tr ',' '-')
            run T7 enum "$preset" "$seed" "ret-$mode-$tag-clean" \
                "$t7 --bucket-mode $mode --object-time stamped --retention-hours $ret"
            run T7 enum "$preset" "$seed" "ret-$mode-$tag-loss5" \
                "$t7 --bucket-mode $mode --object-time stamped --retention-hours $ret --extra-loss 0.05"
        done
        if [[ "$mode" == "content" ]]; then
            run T7 enum "$preset" "$seed" "ret-rx-content" \
                "$t7 --bucket-mode content --object-time rx --retention-hours 48"
        fi
    done
    for ret in 24 48 72 24,48,72; do
        local tag=$(printf '%s' "$ret" | tr ',' '-')
        run T7 enum "$preset" "$seed" "ret-rx-time-$tag-clean" \
            "$t7 --bucket-mode time --object-time rx --retention-hours $ret"
        run T7 enum "$preset" "$seed" "ret-rx-time-$tag-skew" \
            "$t7 --bucket-mode time --object-time rx --retention-hours $ret --clock-skew-ms 600000"
    done
    for age in 6 24 48; do
        local rets="24"
        if [[ "$age" == "24" ]]; then rets="24 48"; fi
        if [[ "$age" == "48" ]]; then rets="24 48 72"; fi
        for ret in $rets; do
            local tag=$(printf '%s' "$ret" | tr ',' '-')
            for mode in content time; do
                run T2 enum "$preset" "$seed" "ret-hole$age-$mode-$tag" \
                    "--n 20 --cadence production --behind 8 --hours $((age + 12)) --return-after-h $age --preload-buckets 8 --change-adverts --window-hours 24 --window-margin-s 300 --servers 4 --coordination leaderless --object-time stamped --retention-hours $ret --bucket-mode $mode"
            done
        done
    done
    for mode in content time; do
        run T2 enum "$preset" "$seed" "ret-hole24-rx-$mode" \
            "--n 20 --cadence production --behind 8 --hours 36 --return-after-h 24 --preload-buckets 8 --change-adverts --window-hours 24 --window-margin-s 300 --servers 4 --coordination leaderless --object-time rx --retention-hours 48 --bucket-mode $mode"
    done
    for cap in 4 8 16; do
        run T7 enum "$preset" "$seed" "ret-sketch-t7-c$cap" \
            "$t7 --bucket-mode content --sketch-capacity $cap"
        run T2 enum "$preset" "$seed" "ret-sketch-t2-c$cap" \
            "--n 20 --cadence production --behind 8 --hours 36 --return-after-h 24 --preload-buckets 8 --change-adverts --window-hours 24 --window-margin-s 300 --servers 4 --coordination leaderless --sketch-capacity $cap --bucket-mode content"
    done
    run T7 enum "$preset" "$seed" "ret-sketch-t7-off" \
        "$t7 --bucket-mode content --no-enum-advert-sketch"
    run T2 enum "$preset" "$seed" "ret-sketch-t2-off" \
        "--n 20 --cadence production --behind 8 --hours 36 --return-after-h 24 --preload-buckets 8 --change-adverts --window-hours 24 --window-margin-s 300 --servers 4 --coordination leaderless --no-enum-advert-sketch --bucket-mode content"
}

calibration_cells() {
    local seed="$1"
    for arm in chain enum sketch; do
        run T2 "$arm" SHORT_FAST "$seed" "calib-n20" \
            "--n 20 --hours 0.3 --calibration --spacing 15"
        run T2 "$arm" SHORT_FAST "$seed" "calib-n5" \
            "--n 5 --hours 0.3 --calibration --spacing 15 --bucket-slots 3"
        run T17 "$arm" SHORT_FAST "$seed" "calib-n20" \
            "--n 20 --hours 0.3 --calibration --spacing 15 --provide-transport broadcast"
        run T17 "$arm" SHORT_FAST "$seed" "calib-n5" \
            "--n 5 --hours 0.3 --calibration --spacing 15 --provide-transport broadcast --bucket-slots 3"
        run T7 "$arm" SHORT_FAST "$seed" "calib-2h" \
            "--hours 2 --calibration --bench-load --bucket-slots 8"
    done
    run T2 chain SHORT_FAST "$seed" "calib-chain-n20-noscratch" \
        "--n 20 --hours 0.3 --calibration --spacing 15 --chain-scratch off"
    run T17 enum SHORT_FAST "$seed" "calib-t17-n20-dm" \
        "--n 20 --hours 0.3 --calibration --spacing 15 --provide-transport dm"
}

# The same cell with nobody away: the control the cost of an absence is read against.
_noabs_cell() {
    local scenario="$1"; local arm="$2"; local preset="$3"; local seed="$4"
    local name="$5"; local out="$6"; local noabs="$7"; local extra="$8"
    if [[ -s "$noabs" ]]; then echo "skip $name-noabs (exists)"; return 0; fi
    local token="$BASHPID"
    if ! _claim "$LOCK/$name-noabs" "$noabs" "$token"; then
        echo "skip $name-noabs (claimed)"
        return 0
    fi
    local tmpdir="$OUT/.tmp/$name-noabs"
    local unit="sfpp-$name-noabs-$token"
    TMPDIR_CELL="$tmpdir"
    mkdir -p "$tmpdir"
    _install_traps "$LOCK/$name-noabs" "$token" "$tmpdir" "$unit"
    local dirty_flag=""
    if [[ "${ALLOW_DIRTY:-0}" == "1" ]]; then
        dirty_flag="--allow-dirty"
    fi
    local decoder_flag=""
    if [[ "$ALLOW_PYTHON_DECODER" == "1" ]]; then
        decoder_flag="--allow-python-decoder"
    fi
    echo "run  $name-noabs"
    set +e
    _run_scoped "$unit" bash -c \
        "cd '$ROOT' && exec timeout -k 30 '$CELL_TIMEOUT_S' '$PY' -m sfpp.bench --scenario '$scenario' --arm '$arm' --preset '$preset' --seed $seed --out '$noabs' $extra --no-absence $SMOKE_FLAG $dirty_flag $decoder_flag"
    local status=$?
    set -e
    _release "$LOCK/$name-noabs" "$token"
    rm -rf "$tmpdir"
    if [[ $status -ne 0 ]]; then
        printf '%s\t%s-noabs\tstatus=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$name" "$status" \
            >> "$FAILURES"
        echo "FAIL $name-noabs (status $status; logged to $FAILURES)"
    fi
}

# The uk-mesh-region mesh with the eastcoast-mesh text replay: the standard cell and its controls. The replay file
# and topology are named on the command line of every cell, so a result says which it used.
UK_MESH_REGION_BASE="--cadence production --preload-buckets 8 --change-adverts --coordination leaderless --object-time stamped --window-margin-s 300 --retention-rows 0 --advert-arm W --advert-window-capacity adaptive --item-dedupe --elapsed-windows --retention-hours 48 --window-hours 24 --hours 24 --region EU_N_868 --topology-file $UK_MESH_REGION_TOPOLOGY --replay-texts $UK_MESH_REGION_REPLAY --first-held-out auto"
UK_MESH_REGION_AWAY="--away-archive 0 --away-h 6,12"
ne_cells() {
    local seed="$1"
    # One off control for every transport arm of this seed and day.
    local CONTROL_KEY="ne-$(printf '%s|%s|%s' "$UK_MESH_REGION_TOPOLOGY" "$UK_MESH_REGION_REPLAY" "$UK_MESH_REGION_AWAY" | sha1sum | cut -c1-8)-s$seed"
    # The standard cell: item frames broadcast, archive 0 away from 6 h to 12 h, with the SF++-off
    # control (the nodes it would have run on only hear the air) and the no-absence control.
    CELL_PAIRED=1 CELL_NOABS=1 run T2 enum NARROW_SLOW "$seed" "ne-base" "$UK_MESH_REGION_BASE $UK_MESH_REGION_AWAY --provide-transport broadcast"
    # Decision D26's model: addressed and next-hop routed, but channel-encrypted, so an overhearing
    # node runs the filing logic on it too.
    CELL_PAIRED=0 CELL_NOABS=0 run T2 enum NARROW_SLOW "$seed" "ne-addressed" "$UK_MESH_REGION_BASE $UK_MESH_REGION_AWAY --provide-transport addressed"
    # The counterfactual: addressed to the requester only, and no bystander files it.
    CELL_PAIRED=0 CELL_NOABS=0 run T2 enum NARROW_SLOW "$seed" "ne-dm" "$UK_MESH_REGION_BASE $UK_MESH_REGION_AWAY --provide-transport dm"
}
# The same day replayed without its repeat receptions of one text (README 5.12), with its own SF++-off
# control. Only when UK_MESH_REGION_UNIQUE_SEEDS names seeds.
ne_unique_cells() {
    local seed="$1"
    local CONTROL_KEY="ne-uniq-$(printf '%s|%s|%s' "$UK_MESH_REGION_TOPOLOGY" "$UK_MESH_REGION_REPLAY_UNIQUE" "$UK_MESH_REGION_AWAY" | sha1sum | cut -c1-8)-s$seed"
    CELL_PAIRED=1 CELL_NOABS=0 run T2 enum NARROW_SLOW "$seed" "ne-base-uniq" "$UK_MESH_REGION_BASE $UK_MESH_REGION_AWAY --provide-transport broadcast --replay-texts $UK_MESH_REGION_REPLAY_UNIQUE"
}

run_all() {
    if [[ "$TIER" == "ne" ]]; then
        for seed in $UK_MESH_REGION_SEEDS; do
            ne_cells "$seed"
        done
        for seed in ${UK_MESH_REGION_UNIQUE_SEEDS-}; do
            ne_unique_cells "$seed"
        done
        return
    fi
    if [[ "$TIER" == "calibration" ]]; then
        CALIB_SEEDS=${CALIB_SEEDS:-"1 2 3 4 5 6 7 8 9 10"}
        for seed in $CALIB_SEEDS; do
            calibration_cells "$seed"
        done
        return
    fi
    if [[ "$TIER" == "d18" ]]; then
        for seed in $D18_SEEDS; do
            d18_cells "$D18_PRESET" "$seed"
        done
        return
    fi
    if [[ "$TIER" == "retention" ]]; then
        for seed in $RET_SEEDS; do
            retention_cells "SHORT_FAST" "$seed"
        done
        return
    fi
    if [[ "$TIER" == "retry" ]]; then
        for seed in $RETRY_SEEDS; do
            retry_cells "SHORT_FAST" "$seed"
        done
        return
    fi
    if [[ "$TIER" == "q2d" ]]; then
        for seed in $Q2D_SEEDS; do
            q2d_cells "SHORT_FAST" "$seed"
        done
        return
    fi
    if [[ "$TIER" == "q2e" ]]; then
        for seed in $Q2E_SEEDS; do
            q2e_cells "SHORT_FAST" "$seed"
        done
        return
    fi
    if [[ "$TIER" == "q2f" ]]; then
        for seed in $Q2F_SEEDS; do
            q2f_cells "SHORT_FAST" "$seed"
        done
        return
    fi
    if [[ "$TIER" == "q2g" ]]; then
        for seed in $Q2G_SEEDS; do
            q2g_cells "SHORT_FAST" "$seed"
        done
        return
    fi
    if [[ "$TIER" == "q2h" ]]; then
        for seed in $Q2H_SEEDS; do
            q2h_cells "SHORT_FAST" "$seed"
        done
        return
    fi
    if [[ "$TIER" == "q2c" ]]; then
        for seed in $Q2C_SEEDS; do
            q2c_cells "SHORT_FAST" "$seed"
        done
        return
    fi
    if [[ "$TIER" == "q2i" ]]; then
        for seed in $Q2I_SEEDS; do
            q2i_cells "SHORT_FAST" "$seed"
        done
        return
    fi
    if [[ "$TIER" == "q2j" ]]; then
        for seed in $Q2J_SEEDS; do
            q2j_cells "SHORT_FAST" "$seed"
        done
        return
    fi
    if [[ "$TIER" == "q2j2" ]]; then
        for seed in $Q2J2_SEEDS; do
            q2j2_cells "SHORT_FAST" "$seed"
        done
        return
    fi
    if [[ "$TIER" == "q2l" ]]; then
        for preset in SHORT_FAST NARROW_SLOW; do
            for seed in $Q2L_SEEDS; do
                q2l_cells "$preset" "$seed"
            done
        done
        return
    fi
    for preset in $PRESETS; do
        for seed in $SEEDS; do
            [[ "$TIER" == "2" ]] || tier1_cells "$preset" "$seed"
            if [[ "$TIER" == "all" ]]; then wait; fi
            [[ "$TIER" == "1" ]] || tier2_cells "$preset" "$seed"
        done
    done
    for preset in $PRESETS; do
        for seed in $EXTRA_SEEDS; do
            [[ "$TIER" == "2" ]] || tier1_extra_cells "$preset" "$seed"
        done
    done
}

_verify_run() {
    EXPECTED_FILE="$OUT/expected-$TIER.txt"
    : > "$EXPECTED_FILE"
    VERIFY=1
    VERIFY_EXPECTED=0
    VERIFY_MISSING=0
    VERIFY_FAILED=0
    run_all
    set +e
    DUP=$("$PY" -m sfpp.runner verify --dir "$OUT" --min-hours "${DUP_MIN_HOURS:-1}" 2>&1)
    DUP_STATUS=$?
    set -e
    DUP_FOUND=0
    if [[ -n "$DUP" ]]; then
        while IFS= read -r line; do
            echo "$line"
            case "$line" in
                DUPLICATE*|INVALID*)
                    VERIFY_FAILED=$((VERIFY_FAILED + 1))
                    DUP_FOUND=$((DUP_FOUND + 1))
                    ;;
                *)
                    echo "DUPLICATE-CHECK ERROR: $line"
                    VERIFY_FAILED=$((VERIFY_FAILED + 1))
                    DUP_FOUND=$((DUP_FOUND + 1))
                    ;;
            esac
        done <<< "$DUP"
    fi
    if [[ $DUP_STATUS -ne 0 ]]; then
        echo "DUPLICATE-CHECK FAILED (status $DUP_STATUS)"
        if [[ $DUP_FOUND -eq 0 ]]; then
            VERIFY_FAILED=$((VERIFY_FAILED + 1))
        fi
    fi
    echo "VERIFY tier=$TIER expected=$VERIFY_EXPECTED missing=$VERIFY_MISSING failed=$VERIFY_FAILED (list $EXPECTED_FILE)"
    if [[ $VERIFY_MISSING -gt 0 || $VERIFY_FAILED -gt 0 ]]; then
        VERIFY=0
        return 1
    fi
    VERIFY=0
    return 0
}

if [[ "$VERIFY" == "1" ]]; then
    _verify_run || exit 1
    exit 0
fi

# Estimate first: same loops, but run() only counts. Tier 1 comes first for every seed.
COUNT_ONLY=1
SAVED_TIER=$TIER
TIER=1
run_all
T1_SHORT=$EST_SHORT
T1_LONG=$EST_LONG
TIER=$SAVED_TIER
EST_CELLS=0
EST_SHORT=0
EST_LONG=0
run_all
COUNT_ONLY=0
T1_RUNS=$((T1_SHORT + T1_LONG))
T1_HOURS=$(
    "$PY" - "$T1_SHORT" "$T1_LONG" "$PARALLEL" "$MEAN_SHORT_S" "$MEAN_LONG_S" <<'PY'
import sys
short, long, parallel, ms, ml = map(float, sys.argv[1:])
seconds = (short * ms + long * ml) / max(1.0, parallel)
print(f"{seconds / 3600.0:.1f}")
PY
)
echo "estimate: ${EST_CELLS} cells (${EST_SHORT} short runs, ${EST_LONG} long runs incl. off)"
echo "estimate: tier1 ${T1_RUNS} runs at PARALLEL=$PARALLEL ~ ${T1_HOURS} h (short ${MEAN_SHORT_S}s, long ${MEAN_LONG_S}s)"
if [[ "$ESTIMATE_ONLY" == "1" ]]; then
    exit 0
fi

run_all
wait
_verify_run || exit 1
RAN=$(find "$OUT" -maxdepth 1 -name '*.json' | wc -l)
FAILED=0
if [[ -s "$FAILURES" ]]; then
    while IFS=$'\t' read -r _stamp name _status; do
        if [[ -s "$OUT/$name.json" ]] && _valid_result "$OUT/$name.json"; then
            continue
        fi
        FAILED=$((FAILED + 1))
    done < "$FAILURES"
fi
echo "done: $RAN results in $OUT"
if [[ $FAILED -gt 0 ]]; then
    echo "failures: $FAILED (see $FAILURES)"
fi
if [[ -e "$OUT/.stamp-mismatch" ]]; then
    echo "stopped: a cell's code stamp changed during the run" >&2
    exit 75
fi
if [[ "$SMOKE" == "1" ]]; then
    echo "SMOKE ran=$RAN failed=$FAILED"
    [[ $FAILED -eq 0 ]] || exit 1
fi
