#!/usr/bin/env bash
# D1 arms campaign: bench scenarios T2/T6/T16/T7 for arms A/B/C/D/E, both presets, 10 seeds,
# plus the salted-ID and sliding-window variants. Each run is one memory-capped process; results
# are JSON under /home/user/Meshtasticatom-sim-results/d1-arms-<sha>/ (OUT default).
#
# Run (do not launch it from a 6 GB shared box without reading the estimate in README):
#   bash /home/user/Meshtasticatom-wt/sim-current-reality/sfpp/run-d1-arms.sh
#
# ROOT and OUT come from the environment, so a frozen snapshot worktree can be used:
#   SMOKE=1 bash run-d1-arms.sh  # one seed of every cell, on and off; zero failures required
#   ROOT=/path/to/snapshot OUT=/home/user/Meshtasticatom-sim-results/d1-arms-<sha> bash run-d1-arms.sh
# OUT defaults to d1-arms-<short sha>. It does not delete or overwrite an existing result.
set -euo pipefail

ROOT=${ROOT:-/home/user/Meshtasticatom-wt/sim-current-reality}
PY=${PY:-/home/user/Meshtasticatom/.venv/bin/python}
SHORT_SHA=$(git -C "$ROOT" rev-parse --short HEAD 2>/dev/null || echo unknown)
SMOKE=${SMOKE:-0}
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
RAN=0
FAILED=0

mkdir -p "$OUT"

run() {
    local scenario="$1"; shift
    local arm="$1"; shift
    local preset="$1"; shift
    local seed="$1"; shift
    local tag="$1"; shift
    local name
    name=$(printf '%s__%s__%s__s%02d__%s' "$scenario" "$arm" "$preset" "$seed" "$tag")
    local out="$OUT/$name.json"
    if [[ -s "$out" ]]; then
        echo "skip $name (exists)"
        return 0
    fi
    echo "run  $name"
    local dirty_flag=""
    if [[ "${ALLOW_DIRTY:-0}" == "1" ]]; then
        dirty_flag="--allow-dirty"
    fi
    local status=0
    set +e
    systemd-run --user --scope -q \
        -p MemoryMax=1500M -p MemorySwapMax=512M \
        nice -n 10 bash -c \
        "cd '$ROOT' && exec '$PY' -m sfpp.bench --scenario '$scenario' --arm '$arm' --preset '$preset' --seed $seed --out '$out' $* $SMOKE_FLAG $dirty_flag"
    status=$?
    set -e
    if [[ $status -ne 0 ]]; then
        printf '%s\t%s\tstatus=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$name" "$status" \
            >> "$FAILURES"
        echo "FAIL $name (status $status; logged to $FAILURES)"
        FAILED=$((FAILED + 1))
        return 0
    fi
    RAN=$((RAN + 1))
    # The paired SF++-off run replays the same scenario events with no servers.
    local off="$OUT/$name-off.json"
    if [[ -s "$off" ]]; then
        echo "skip $name-off (exists)"
        return 0
    fi
    echo "run  $name-off"
    status=0
    set +e
    systemd-run --user --scope -q \
        -p MemoryMax=1500M -p MemorySwapMax=512M \
        nice -n 10 bash -c \
        "cd '$ROOT' && exec '$PY' -m sfpp.bench --scenario '$scenario' --arm '$arm' --preset '$preset' --seed $seed --out '$off' $* --baseline --roles-from '$out' $SMOKE_FLAG $dirty_flag"
    status=$?
    set -e
    if [[ $status -ne 0 ]]; then
        printf '%s\t%s-off\tstatus=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$name" "$status" \
            >> "$FAILURES"
        echo "FAIL $name-off (status $status; logged to $FAILURES)"
        FAILED=$((FAILED + 1))
    else
        RAN=$((RAN + 1))
    fi
}

for preset in $PRESETS; do
    for seed in $SEEDS; do
        # T2/M13 at the production 60-minute EnumInterval, several targets.
        for n in 1 5 20; do
            for arm in $ARMS; do
                run T2 "$arm" "$preset" "$seed" "n$n-prod" \
                    "--n $n --cadence production --behind 8 --hours 4"
            done
        done
        # T6 at the same production cadence.
        for arm in $ARMS; do
            run T6 "$arm" "$preset" "$seed" "n20-prod" \
                "--n 20 --cadence production --behind 8 --hours 4"
        done
        # Stage 8f x 8g: rotation and the mid-exchange advert policy, crossed.
        for arm in sketch detector enum; do
            for rotation in round-robin 8f; do
                for busy in firmware 8g; do
                    run T2 "$arm" "$preset" "$seed" "n20-prod-$rotation-$busy" \
                        "--n 20 --cadence production --behind 8 --hours 4 \
                         --advert-rotation $rotation --busy-adverts $busy"
                    run T7 "$arm" "$preset" "$seed" "24h-$rotation-$busy" \
                        "--hours 24 --cadence production \
                         --advert-rotation $rotation --busy-adverts $busy"
                done
            done
        done
        # The bench-cadence cells are kept and labelled.
        for arm in $ARMS; do
            run T2 "$arm" "$preset" "$seed" "n20-bench" "--n 20 --cadence bench --behind 8"
        done
        # T16: five writer-missed texts.
        for arm in $ARMS; do
            run T16 "$arm" "$preset" "$seed" "k5" "--k 5"
        done
        # T7: two hours of churn, plus a 24 h cell for D19's W.
        for arm in $ARMS; do
            run T7 "$arm" "$preset" "$seed" "2h" "--hours 2"
            run T7 "$arm" "$preset" "$seed" "24h" "--hours 24"
        done
        # Oracle cells: the G2 authority-to-follower mode, for A/B/C/E.
        for arm in sketch detector enum coded; do
            run T2 "$arm" "$preset" "$seed" "n20-oracle" "--n 20 --coordination authority"
            run T6 "$arm" "$preset" "$seed" "n20-oracle" "--n 20 --coordination authority"
            run T16 "$arm" "$preset" "$seed" "k5-oracle" "--k 5 --coordination authority"
            run T7 "$arm" "$preset" "$seed" "2h-oracle" "--hours 2 --coordination authority"
        done
        # D18 leaderless schemes: content-derived and time buckets (local is the base cells).
        for arm in sketch detector enum coded; do
            for scheme in content time; do
                run T2 "$arm" "$preset" "$seed" "n20-$scheme" "--n 20 --bucket-mode $scheme"
            done
        done
        # Capacity sweep for the D18 schemes (August used 50 under local numbering).
        for scheme in local content time; do
            for cap in 4 16 50; do
                run T2 enum "$preset" "$seed" "n20-$scheme-c$cap" \
                    "--n 20 --bucket-mode $scheme --capacity $cap"
            done
        done
        # One cell per scheme and arm with the busiest archive absent for the whole run.
        for arm in sketch detector enum coded; do
            for scheme in local content time; do
                run T2 "$arm" "$preset" "$seed" "n20-$scheme-absent" \
                    "--n 20 --bucket-mode $scheme --absent-busiest"
            done
        done
        # Salted short IDs, and the deliberate ground collision, on the arms that use short IDs.
        for arm in sketch detector enum; do
            run T2 "$arm" "$preset" "$seed" "n20-salt" "--n 20 --short-id-salt per-advert"
            run T2 "$arm" "$preset" "$seed" "n20-salt-ground" \
                "--n 20 --short-id-salt per-advert --ground-collision"
        done
        # Sliding windows, 16/32/64, on the sketch arm (B/C detectors are bucket-based).
        for arm in sketch; do
            for size in 16 32 64; do
                run T2 "$arm" "$preset" "$seed" "n20-w$size" \
                    "--n 20 --bucket-mode window --window-size $size"
            done
        done
        # Scratch promotion off: the pre-fix re-fetch, for A and C.
        for arm in sketch detector enum; do
            run T2 "$arm" "$preset" "$seed" "n20-scratchoff" "--n 20 --scratch-promotion off"
            run T16 "$arm" "$preset" "$seed" "k5-scratchoff" "--k 5 --scratch-promotion off"
        done
        # T17: two archives reconcile while a third, also away, listens; M14 per transport.
        for arm in sketch detector enum coded; do
            for transport in dm broadcast; do
                run T17 "$arm" "$preset" "$seed" "n20-$transport" \
                    "--n 20 --provide-transport $transport"
            done
        done
        # Passive reception: broadcast provides, with 1/2/4/8 nodes behind (bench cadence).
        for arm in sketch detector enum coded; do
            for behind in 1 2 4 8; do
                run T2 "$arm" "$preset" "$seed" "n20-pb$behind" \
                    "--n 20 --provide-transport broadcast --behind $behind --cadence bench"
            done
        done
    done
done

# Seeds 11-20, only for the M13 production and T17/M14 cells Tom named.
for preset in $PRESETS; do
    for seed in $EXTRA_SEEDS; do
        for n in 1 5 20; do
            for arm in $ARMS; do
                run T2 "$arm" "$preset" "$seed" "n$n-prod" \
                    "--n $n --cadence production --behind 8 --hours 4"
            done
        done
        for arm in $ARMS; do
            run T6 "$arm" "$preset" "$seed" "n20-prod" \
                "--n 20 --cadence production --behind 8 --hours 4"
        done
        for arm in sketch detector enum; do
            for rotation in round-robin 8f; do
                for busy in firmware 8g; do
                    run T2 "$arm" "$preset" "$seed" "n20-prod-$rotation-$busy" \
                        "--n 20 --cadence production --behind 8 --hours 4 \
                         --advert-rotation $rotation --busy-adverts $busy"
                    run T7 "$arm" "$preset" "$seed" "24h-$rotation-$busy" \
                        "--hours 24 --cadence production \
                         --advert-rotation $rotation --busy-adverts $busy"
                done
            done
        done
        for arm in sketch detector enum coded; do
            for transport in dm broadcast; do
                run T17 "$arm" "$preset" "$seed" "n20-$transport" \
                    "--n 20 --provide-transport $transport"
            done
        done
    done
done

echo "done: $(find "$OUT" -name '*.json' | wc -l) results in $OUT"
if [[ -s "$FAILURES" ]]; then
    echo "failures: $(wc -l < "$FAILURES") (see $FAILURES)"
fi
if [[ "$SMOKE" == "1" ]]; then
    echo "SMOKE ran=$RAN failed=$FAILED"
    [[ $FAILED -eq 0 ]] || exit 1
fi
