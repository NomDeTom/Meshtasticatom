"""A stub-driven harness for `run-d1-arms.sh`: claims, VERIFY ordering, and cleanup."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "sfpp" / "run-d1-arms.sh"

STUB_BENCH = """#!/usr/bin/env bash
all_args="$*"
out=""; scenario="T2"; hours="0.1"; baseline="false"
while (( "$#" )); do
  case "$1" in
    --out) out="$2"; shift 2;;
    --scenario) scenario="$2"; shift 2;;
    --hours) hours="$2"; shift 2;;
    --baseline) baseline="true"; shift;;
    *) shift;;
  esac
done
cell=$(basename "$out" .json)
printf '%s\\n' "$out" >> "$BENCH_LOG"
printf '%s\\t%s\\n' "$out" "$all_args" >> "${ARGS_LOG:-/dev/null}"
if [[ -n "${TMPDIR:-}" ]]; then mkdir -p "$TMPDIR/sfpp-campaign-test"; fi
printf '{"scenario":"%s","arm":"enum","preset":"SHORT_FAST","seed":1,"hours":%s,"sim_version":"test","baseline":%s,"cell":"%s","sfpp":{"enum_requests":1},"sr_bytes":10,"catchup_s":1}\\n' \
  "$scenario" "$hours" "$baseline" "$cell" > "$out"
"""

PY_WRAPPER = """#!/usr/bin/env bash
if [[ "$1" == "-m" && "$2" == "sfpp.native_sketch" && "$3" == "--build" ]]; then
  mkdir -p "$ROOT/sfpp"
  printf 'x\n' > "$ROOT/sfpp/stub.py"
  printf 'binary\n' > "$ROOT/sfpp/oracle"
  exit 0
fi
if [[ "$1" == "-m" && "$2" == "sfpp.bench" ]]; then exec "$STUB_BENCH" "$@"; fi
if [[ "$1" == "-m" && "$2" == "sfpp.runner" && "$3" == "verify" && "${BROKEN_VERIFY:-0}" == "1" ]]; then
  echo "runner exploded" >&2
  exit 3
fi
exec "$REAL_PY" "$@"
"""

FAKE_SYSTEMD_RUN = """#!/usr/bin/env python3
import json, os, sys

args = sys.argv[1:]
log = os.environ.get("SCOPE_LOG")
if log:
    with open(log, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(args) + "\\n")
env = {}
i = 0
while i < len(args):
    arg = args[i]
    if arg in ("--user", "--scope", "-q"):
        i += 1
        continue
    if arg.startswith("--unit="):
        i += 1
        continue
    if arg.startswith("--setenv="):
        key, _, value = arg[len("--setenv="):].partition("=")
        env[key] = value
        i += 1
        continue
    if arg in ("-p", "--property"):
        i += 2
        continue
    break
os.environ.update(env)
cmd = args[i:]
os.execvp(cmd[0], cmd)
"""

FAKE_SYSTEMCTL = "#!/usr/bin/env bash\nexit 0\n"


class RunnerScript(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.root = base / "root"
        self.root.mkdir()
        self.out = base / "out"
        self.out.mkdir()
        self.bin = base / "bin"
        self.bin.mkdir()
        self.bench_log = base / "bench.log"
        self.args_log = base / "args.log"
        self.scope_log = base / "scope.log"
        for name, text in (
            ("stub_bench.sh", STUB_BENCH),
            ("pywrap.sh", PY_WRAPPER),
            ("systemd-run", FAKE_SYSTEMD_RUN),
            ("systemctl", FAKE_SYSTEMCTL),
        ):
            path = self.bin / name
            path.write_text(text, encoding="utf-8")
            path.chmod(0o755)
        self.env = os.environ.copy()
        self.env.update(
            {
                "ROOT": str(self.root),
                "PY": str(self.bin / "pywrap.sh"),
                "OUT": str(self.out),
                "PARALLEL": "1",
                "ALLOW_DIRTY": "1",
                "PATH": f"{self.bin}:{os.environ['PATH']}",
                "PYTHONPATH": str(ROOT),
                "STUB_BENCH": str(self.bin / "stub_bench.sh"),
                "REAL_PY": sys.executable,
                "BENCH_LOG": str(self.bench_log),
                "ARGS_LOG": str(self.args_log),
                "SCOPE_LOG": str(self.scope_log),
            }
        )

    def tearDown(self):
        self.tmp.cleanup()

    def run_script(self, **extra):
        env = self.env.copy()
        env.update({key: str(value) for key, value in extra.items()})
        return subprocess.run(
            ["bash", str(SCRIPT)],
            cwd=str(ROOT),
            env=env,
            text=True,
            capture_output=True,
            timeout=300,
        )

    def _d18(self):
        return self.run_script(TIER="d18", D18_SEEDS="1", DUP_MIN_HOURS="999")

    def _init_dirty_repo(self):
        subprocess.run(["git", "-C", str(self.root), "init", "-q"], check=True)
        subprocess.run(
            ["git", "-C", str(self.root), "-c", "user.name=T", "-c", "user.email=t@e",
             "commit", "--allow-empty", "-qm", "base"],
            check=True,
        )
        (self.root / "dirty.txt").write_text("x")

    def test_the_manifest_is_written_after_the_decoder_is_built(self):
        finished = self.run_script(TIER="d18", D18_SEEDS="1", DUP_MIN_HOURS="999")
        self.assertEqual(finished.returncode, 0, finished.stderr)
        manifest = json.loads((self.out / "manifest.json").read_text())
        self.assertTrue((self.root / "sfpp" / "oracle").is_file())
        # The stub build creates the oracle, so a manifest written first would hash without it.
        import hashlib

        digest = hashlib.sha256()
        for path in sorted((self.root / "sfpp").glob("*.py")) + [self.root / "sfpp" / "oracle"]:
            digest.update(path.name.encode())
            digest.update(b"\0")
            digest.update(path.read_bytes())
            digest.update(b"\0")
        self.assertEqual(manifest["content_sha256"], digest.hexdigest())

    def test_the_runner_refuses_a_dirty_tree(self):
        self._init_dirty_repo()
        finished = self.run_script(TIER="d18", D18_SEEDS="1", DUP_MIN_HOURS="999", ALLOW_DIRTY="")
        self.assertEqual(finished.returncode, 1)
        self.assertIn("refuses a dirty tree", finished.stderr)

    def test_a_manifest_stamp_mismatch_stops_the_campaign(self):
        (self.out / "manifest.json").write_text(json.dumps({"stamp": "other-tree"}))
        finished = self.run_script(TIER="d18", D18_SEEDS="1", DUP_MIN_HOURS="999")
        self.assertEqual(finished.returncode, 1)
        self.assertIn("code stamp differs", finished.stderr)

    def _tier2_enum(self, **extra):
        base = dict(
            TIER="2",
            ARMS="enum",
            SEEDS="1",
            EXTRA_SEEDS="",
            PRESETS="SHORT_FAST",
            DUP_MIN_HOURS="999",
        )
        base.update(extra)
        return self.run_script(**base)

    def _bench_calls(self, path):
        if not self.bench_log.exists():
            return 0
        return sum(
            1
            for line in self.bench_log.read_text(encoding="utf-8").splitlines()
            if line == str(path)
        )

    def test_d18_cells_run_cleanly_under_the_scope_and_leave_no_scratch(self):
        finished = self._d18()
        self.assertEqual(finished.returncode, 0, finished.stdout + finished.stderr)
        self.assertIn("VERIFY tier=d18 expected=43 missing=0 failed=0", finished.stdout)
        self.assertEqual(
            len(self.bench_log.read_text(encoding="utf-8").splitlines()), 43
        )
        scopes = [
            json.loads(line)
            for line in self.scope_log.read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual(len(scopes), 43)
        for argv in scopes:
            self.assertIn("--unit=sfpp-", " ".join(argv))
            self.assertIn("RuntimeMaxSec=7200", argv)
            self.assertTrue(any(arg.startswith("--setenv=TMPDIR=") for arg in argv))
        self.assertEqual(sorted(self.out.glob(".tmp/*")), [])
        loss5 = [
            line.split("\t", 1)[1]
            for line in self.args_log.read_text(encoding="utf-8").splitlines()
            if "d18-t7-" in line and "loss5" in line
        ]
        self.assertTrue(loss5)
        for argv in loss5:
            self.assertIn("--extra-loss 0.05", argv)

    def test_retention_tier_runs_and_carries_the_q2b_flags(self):
        finished = self.run_script(
            TIER="retention", RET_SEEDS="1", DUP_MIN_HOURS="999"
        )
        self.assertEqual(finished.returncode, 0, finished.stdout + finished.stderr)
        self.assertIn("VERIFY tier=retention expected=47 missing=0 failed=0", finished.stdout)
        args = self.args_log.read_text(encoding="utf-8")
        self.assertIn("--retention-hours", args)
        self.assertIn("--object-time stamped", args)
        self.assertIn("--window-hours 24", args)
        self.assertIn("--sketch-capacity 16", args)

    def test_q2d_tier_has_the_window_summary_cells(self):
        finished = self.run_script(TIER="q2d", DUP_MIN_HOURS="999")
        self.assertEqual(finished.returncode, 0, finished.stdout + finished.stderr)
        self.assertIn("VERIFY tier=q2d expected=130 missing=0 failed=0", finished.stdout)
        args = self.args_log.read_text(encoding="utf-8")
        self.assertIn("--window-summary broadcast", args)
        self.assertIn("--listen-only-archives 1", args)
        self.assertIn("--area 10", args)
        self.assertIn("--min-dist 1", args)

    def test_q2e_tier_has_the_170_cell_range_matrix(self):
        finished = self.run_script(TIER="q2e", DUP_MIN_HOURS="999")
        self.assertEqual(finished.returncode, 0, finished.stdout + finished.stderr)
        self.assertIn("VERIFY tier=q2e expected=170 missing=0 failed=0", finished.stdout)
        args = self.args_log.read_text(encoding="utf-8")
        self.assertIn("--range-arm A", args)
        self.assertIn("--range-capacity adaptive", args)
        self.assertIn("--passive-bystander 1", args)

    def test_q2f_tier_has_the_70_cell_advert_matrix(self):
        finished = self.run_script(TIER="q2f", DUP_MIN_HOURS="999")
        self.assertEqual(finished.returncode, 0, finished.stdout + finished.stderr)
        self.assertIn("VERIFY tier=q2f expected=70 missing=0 failed=0", finished.stdout)
        args = self.args_log.read_text(encoding="utf-8")
        self.assertIn("--advert-arm W", args)
        self.assertIn("--advert-arm B", args)

    def test_q2g_tier_has_the_70_cell_adaptive_matrix(self):
        finished = self.run_script(TIER="q2g", DUP_MIN_HOURS="999")
        self.assertEqual(finished.returncode, 0, finished.stdout + finished.stderr)
        self.assertIn("VERIFY tier=q2g expected=70 missing=0 failed=0", finished.stdout)
        args = self.args_log.read_text(encoding="utf-8")
        self.assertIn("--advert-window-capacity adaptive", args)

    def test_q2h_tier_has_the_35_cell_dedupe_matrix(self):
        finished = self.run_script(TIER="q2h", DUP_MIN_HOURS="999")
        self.assertEqual(finished.returncode, 0, finished.stdout + finished.stderr)
        self.assertIn("VERIFY tier=q2h expected=35 missing=0 failed=0", finished.stdout)
        args = self.args_log.read_text(encoding="utf-8")
        self.assertIn("--item-dedupe", args)

    def test_q2i_tier_has_the_130_cell_shrink_matrix(self):
        finished = self.run_script(TIER="q2i", DUP_MIN_HOURS="999")
        self.assertEqual(finished.returncode, 0, finished.stdout + finished.stderr)
        self.assertIn("VERIFY tier=q2i expected=130 missing=0 failed=0", finished.stdout)
        args = self.args_log.read_text(encoding="utf-8")
        self.assertIn("--shrink-on-loss", args)
        self.assertIn("--extra-loss 0.10", args)
        self.assertIn("--extra-loss 0.20", args)

    def test_q2j_tier_has_the_260_cell_window_matrix(self):
        finished = self.run_script(TIER="q2j", DUP_MIN_HOURS="999")
        self.assertEqual(finished.returncode, 0, finished.stdout + finished.stderr)
        self.assertIn("VERIFY tier=q2j expected=260 missing=0 failed=0", finished.stdout)
        args = self.args_log.read_text(encoding="utf-8")
        self.assertIn("--wage", args)
        self.assertIn("--wage-tomb", args)
        self.assertIn("--wage-standard-tiers 24,48", args)
        self.assertIn("--joiner-after-h 48", args)
        self.assertIn("--stamp-noise-s 300", args)

    def test_q2j2_tier_has_the_180_cell_edge_matrix(self):
        finished = self.run_script(TIER="q2j2", DUP_MIN_HOURS="999")
        self.assertEqual(finished.returncode, 0, finished.stdout + finished.stderr)
        self.assertIn("VERIFY tier=q2j2 expected=180 missing=0 failed=0", finished.stdout)
        args = self.args_log.read_text(encoding="utf-8")
        self.assertIn("--text-span-h", args)
        self.assertIn("--return-at-h", args)
        self.assertIn("--retention-rows 120", args)
        self.assertIn("--joiner-edge-h 1", args)
        self.assertIn("--joiner-retention-h 48", args)
        self.assertIn("--provide-transport broadcast", args)
        self.assertIn("--wage", args)
        self.assertIn("--wage-tomb", args)

    def test_q2c_tier_has_the_175_cell_passive_matrix(self):
        finished = self.run_script(TIER="q2c", DUP_MIN_HOURS="999")
        self.assertEqual(finished.returncode, 0, finished.stdout + finished.stderr)
        self.assertIn("VERIFY tier=q2c expected=175 missing=0 failed=0", finished.stdout)
        args = self.args_log.read_text(encoding="utf-8")
        self.assertIn("--passive-share 50", args)
        self.assertIn("--holdoff-adverts 4", args)

    def test_q2l_tier_has_the_252_cell_frame_size_matrix(self):
        finished = self.run_script(TIER="q2l", DUP_MIN_HOURS="999")
        self.assertEqual(finished.returncode, 0, finished.stdout + finished.stderr)
        self.assertIn("VERIFY tier=q2l expected=252 missing=0 failed=0", finished.stdout)
        args = self.args_log.read_text(encoding="utf-8")
        self.assertIn("--length-loss-model steep", args)
        self.assertIn("--length-loss-model none", args)
        self.assertIn("--frame-body-max 64", args)
        self.assertIn("--frame-ids-per-listing 10", args)
        self.assertIn("--frame-ids-per-request 20", args)
        self.assertIn("--text-lengths-csv", args)
        self.assertIn("--second-absence-after-h 10", args)
        self.assertIn("--preset NARROW_SLOW", args)
        self.assertIn("--region EU_N_868", args)

    def test_off_only_runs_once_a_valid_result_beats_an_old_failure_and_a_missing_cell_fails(self):
        first = self._tier2_enum()
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        names = [path.name for path in self.out.glob("*.json")]
        self.assertFalse(any("k5-scratchoff" in name for name in names))
        self.assertFalse(
            any(name.startswith("T2__coded") and "-pb" in name for name in names)
        )
        offs = sorted(self.out.glob("*-off.json"))
        self.assertTrue(offs)
        moved = offs[0]
        backup = moved.with_suffix(".moved")
        moved.rename(backup)
        before = self._bench_calls(moved)

        second = self._tier2_enum()
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertTrue(moved.exists())
        self.assertEqual(self._bench_calls(moved), before + 1)

        cell = next(
            path.stem
            for path in sorted(self.out.glob("*__enum__*.json"))
            if not path.name.endswith(("-off.json", "-noabs.json"))
        )
        with open(self.out / "failures.log", "a", encoding="utf-8") as handle:
            handle.write(f"2026-11-24T00:00:00Z\t{cell}\tstatus=1\n")
        verified = self._tier2_enum(VERIFY="1")
        self.assertEqual(verified.returncode, 0, verified.stdout + verified.stderr)
        self.assertNotIn(f"FAILED  {cell}", verified.stdout)

        moved.rename(backup)
        failed = self._tier2_enum(VERIFY="1")
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("MISSING", failed.stdout)
        backup.rename(moved)

    def test_the_duplicate_check_and_a_broken_checker_fail_verify(self):
        self.assertEqual(self._tier2_enum().returncode, 0)
        row = {
            "scenario": "T2",
            "arm": "enum",
            "preset": "SHORT_FAST",
            "seed": 1,
            "hours": 12.0,
            "sim_version": "test",
            "baseline": False,
            "sfpp": {"enum_requests": 1},
            "sr_bytes": 10,
            "catchup_s": 1,
        }
        for name in ("alpha", "beta"):
            text = dict(row)
            text["cell"] = name
            (self.out / f"{name}.json").write_text(json.dumps(text), encoding="utf-8")
        duplicated = self._tier2_enum(VERIFY="1", DUP_MIN_HOURS="1")
        self.assertNotEqual(duplicated.returncode, 0)
        self.assertIn("DUPLICATE OUTCOME", duplicated.stdout)

        broken = self._tier2_enum(VERIFY="1", BROKEN_VERIFY="1")
        self.assertNotEqual(broken.returncode, 0)
        self.assertIn("DUPLICATE-CHECK FAILED", broken.stdout)

    def _logged(self):
        """(output file name, argument string) of every bench call so far."""
        rows = []
        for line in self.args_log.read_text(encoding="utf-8").splitlines():
            out, _, args = line.partition("\t")
            rows.append((Path(out).name, args))
        return rows

    def test_controls_are_opt_in_and_reach_a_tier_that_never_had_them(self):
        plain = self.run_script(TIER="q2h", Q2H_SEEDS="1", DUP_MIN_HOURS="999")
        self.assertEqual(plain.returncode, 0, plain.stdout + plain.stderr)
        self.assertIn("VERIFY tier=q2h expected=7 missing=0 failed=0", plain.stdout)
        self.assertEqual(len(self._logged()), 7)
        # Asking afterwards adds the controls to the cells already there and re-runs none of them.
        both = self.run_script(
            TIER="q2h", Q2H_SEEDS="1", CONTROLS="off,noabs", DUP_MIN_HOURS="999"
        )
        self.assertEqual(both.returncode, 0, both.stdout + both.stderr)
        self.assertIn("VERIFY tier=q2h expected=21 missing=0 failed=0", both.stdout)
        rows = self._logged()
        self.assertEqual(len(rows), 21)
        offs = [args for name, args in rows if name.endswith("-off.json")]
        noabs = [args for name, args in rows if name.endswith("-noabs.json")]
        self.assertEqual((len(offs), len(noabs)), (7, 7))
        for args in offs:
            self.assertIn("--baseline --roles-from", args)
            self.assertNotIn("--no-absence", args)
        for args in noabs:
            self.assertIn("--no-absence", args)
            self.assertNotIn("--baseline", args)

    def test_a_scenario_with_no_absence_gets_no_such_control(self):
        finished = self._tier2_enum(CONTROLS="noabs")
        self.assertEqual(finished.returncode, 0, finished.stdout + finished.stderr)
        names = [name for name, _ in self._logged() if name.endswith("-noabs.json")]
        self.assertTrue(any(name.startswith("T2__") for name in names))
        self.assertTrue(any(name.startswith("T7__") for name in names))
        for name in names:
            self.assertFalse(name.startswith(("T6__", "T16__", "T17__")), name)

    def test_the_uk_mesh_region_tier_runs_the_standard_cell_with_its_controls(self):
        finished = self.run_script(
            TIER="ne",
            UK_MESH_REGION_SEEDS="1",
            UK_MESH_REGION_TOPOLOGY="/data/topology.json",
            UK_MESH_REGION_REPLAY="/data/replay.csv",
            DUP_MIN_HOURS="999",
        )
        self.assertEqual(finished.returncode, 0, finished.stdout + finished.stderr)
        self.assertIn("VERIFY tier=ne expected=5 missing=0 failed=0", finished.stdout)
        by_name = {name: args for name, args in self._logged()}
        base = by_name["T2__enum__NARROW_SLOW__s01__ne-base.json"]
        for flag in (
            "--topology-file /data/topology.json",
            "--replay-texts /data/replay.csv",
            "--away-archive 0 --away-h 6,12",
            "--first-held-out auto",
            "--region EU_N_868",
            "--advert-arm W",
        ):
            self.assertIn(flag, base)
        self.assertIn("--provide-transport broadcast", base)
        offs = [name for name in by_name if name.endswith("-off.json")]
        self.assertEqual(len(offs), 1, "one off control is shared by every transport arm")
        self.assertIn("--baseline", by_name[offs[0]])
        self.assertIn("--no-absence", by_name["T2__enum__NARROW_SLOW__s01__ne-base-noabs.json"])
        self.assertIn(
            "--provide-transport addressed",
            by_name["T2__enum__NARROW_SLOW__s01__ne-addressed.json"],
        )
        self.assertIn(
            "--provide-transport dm", by_name["T2__enum__NARROW_SLOW__s01__ne-dm.json"]
        )

    def test_the_uk_mesh_region_tier_defaults_to_the_v4_world_and_replay(self):
        finished = self.run_script(
            TIER="ne",
            UK_MESH_REGION_SEEDS="1",
            UK_MESH_REGION_UNIQUE_SEEDS="1",
            UK_MESH_REGION_TOPOLOGY="",
            UK_MESH_REGION_REPLAY="",
            UK_MESH_REGION_REPLAY_UNIQUE="",
            DUP_MIN_HOURS="999",
        )
        self.assertEqual(finished.returncode, 0, finished.stdout + finished.stderr)
        self.assertIn("VERIFY tier=ne expected=7 missing=0 failed=0", finished.stdout)
        by_name = {name: args for name, args in self._logged()}
        base = by_name["T2__enum__NARROW_SLOW__s01__ne-base.json"]
        self.assertIn(
            "--topology-file /home/user/mesh-corpus/uk-mesh-region/derived/topology-uk-mesh-region-observed-v4.json",
            base,
        )
        self.assertIn(
            "--replay-texts /home/user/mesh-corpus/uk-mesh-region/derived/same-day/observed-v4/"
            "eastcoast-mesh-replay-busiest24h-unique.csv",
            base,
        )
        uniq = by_name["T2__enum__NARROW_SLOW__s01__ne-base-uniq.json"]
        self.assertIn(
            "--replay-texts /home/user/mesh-corpus/uk-mesh-region/derived/same-day/observed-v4/"
            "eastcoast-mesh-replay-busiest24h-unique.csv",
            uniq,
        )
        self.assertNotIn("observed-v3", base)

    def test_the_unique_replay_cells_are_only_there_when_asked_for(self):
        finished = self.run_script(
            TIER="ne",
            UK_MESH_REGION_SEEDS="1",
            UK_MESH_REGION_UNIQUE_SEEDS="1",
            UK_MESH_REGION_REPLAY_UNIQUE="/data/unique.csv",
            DUP_MIN_HOURS="999",
        )
        self.assertEqual(finished.returncode, 0, finished.stdout + finished.stderr)
        self.assertIn("VERIFY tier=ne expected=7 missing=0 failed=0", finished.stdout)
        by_name = {name: args for name, args in self._logged()}
        uniq = by_name["T2__enum__NARROW_SLOW__s01__ne-base-uniq.json"]
        self.assertTrue(uniq.rindex("--replay-texts /data/unique.csv") > uniq.index("--replay-texts"))
        self.assertIn("--provide-transport broadcast", uniq)
        uniq_offs = [name for name, args in self._logged() if name.endswith("-off.json") and "--replay-texts /data/unique.csv" in args]
        self.assertEqual(len(uniq_offs), 1)


if __name__ == "__main__":
    unittest.main()
