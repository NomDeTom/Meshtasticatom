"""Differential test: the Python sketch against the firmware's C++, case for case.

`pinsketch.py` is a transcription of `src/modules/Native/PinSketch.cpp`, not a reimplementation of
it, and the simulator's conclusions are only worth anything if its sketches are the bytes the
firmware would actually put on the air. This compiles the firmware's own source and diffs the two
implementations case for case, rather than asserting properties of the port alone.

The firmware is a separate repository, so its source has to be found:

    MESHTASTIC_FIRMWARE_ROOT=/path/to/firmware python3 -m sfpp.check_oracle

Without it, a sibling checkout is tried (../MeshtasticFirmware, ../firmware). With no firmware
source reachable the check reports that and exits 0 - it is a cross-repository check and a tree
that cannot see the firmware has not failed anything. Pass --require to turn that into a failure,
which is what a CI job that means to run it should do.

Exit code is non-zero on any divergence.
"""

import os
import random
import subprocess
import sys
from pathlib import Path

from . import pinsketch, sketchindex

HERE = os.path.dirname(os.path.abspath(__file__))
ORACLE = os.path.join(HERE, "oracle")

# Where the firmware's PinSketch lives inside a firmware checkout: `src/sfpp` since the SF++
# refactor moved the portable code there, `src/modules/Native` before it. The first that holds it wins.
FIRMWARE_SOURCES = (os.path.join("src", "sfpp"), os.path.join("src", "modules", "Native"))
FIRMWARE_SOURCE = FIRMWARE_SOURCES[0]


def firmware_source_dir(root):
    """The directory in `root` that holds PinSketch.cpp, or None."""
    for rel in FIRMWARE_SOURCES:
        if os.path.isfile(os.path.join(root, rel, "PinSketch.cpp")):
            return os.path.join(root, rel)
    return None

# The copy carried here, so the check runs without a firmware checkout - CI has none. It is a
# fallback and never a preference: see sfpp/native/PROVENANCE for why that distinction is the whole
# value of the check.
VENDORED = os.path.join(HERE, "native")


def firmware_root():
    """Find the firmware checkout to compile against, or None if none is reachable."""

    def holds_firmware(root):
        return bool(root) and firmware_source_dir(root) is not None

    # An explicit path is answered with itself or with an error, never with somewhere else:
    # falling back to a sibling once gave 628 passing checks against the wrong checkout.
    named = os.environ.get("MESHTASTIC_FIRMWARE_ROOT")
    if named:
        if holds_firmware(named):
            return named
        sys.exit(
            f"MESHTASTIC_FIRMWARE_ROOT={named!r} has no PinSketch.cpp in "
            f"{' or '.join(FIRMWARE_SOURCES)}"
        )

    # A sibling checkout is the usual local arrangement, and was the only one before the move.
    parent = os.path.dirname(os.path.dirname(HERE))
    for root in (
        os.path.join(parent, "MeshtasticFirmware"),
        os.path.join(parent, "firmware"),
    ):
        if holds_firmware(root):
            return root
    return None


def check_vendored_matches(root):
    """Diff the vendored copy against the firmware's, byte for byte. Returns a list of complaints.

    The copy exists so this check can run where no firmware is reachable. That is only worth having
    while the copy is a copy: a drifted one would compile, agree with pinsketch.py, and report every
    check passing while proving nothing but that two files in this repository match each other. So
    wherever a real checkout is present, the copy is held to it.
    """
    problems = []
    for name in ("PinSketch.cpp", "PinSketch.h"):
        theirs = os.path.join(firmware_source_dir(root), name)
        ours = os.path.join(VENDORED, name)
        if not os.path.isfile(ours):
            problems.append(f"{name}: not vendored")
            continue
        with open(theirs, "rb") as f:
            a = f.read()
        with open(ours, "rb") as f:
            b = f.read()
        if a != b:
            problems.append(
                f"{name}: the vendored copy differs from {root} - refresh it and re-run "
                f"(see sfpp/native/PROVENANCE)"
            )
    return problems


def source_dir(root):
    """Where to compile PinSketch from: the firmware if there is one, else the vendored copy."""
    return firmware_source_dir(root) if root else VENDORED


def _digest_files(paths):
    import hashlib

    digest = hashlib.sha256()
    for path in paths:
        digest.update(path.name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def source_fingerprint(root):
    """The sources that decide the oracle binary: the generator and the sketch it compiles."""
    native = Path(source_dir(root))
    return _digest_files(
        [Path(HERE) / "oracle.cpp", native / "PinSketch.cpp", native / "PinSketch.h"]
    )


def stamp_path(dest=None):
    return str(dest or ORACLE) + ".source"


def oracle_is_current(root, dest=None):
    """True when the binary exists and its recorded source hash is the current one."""
    dest = Path(dest or ORACLE)
    if not dest.is_file() or not os.access(dest, os.X_OK):
        return False
    try:
        recorded = Path(stamp_path(dest)).read_text(encoding="utf-8").strip()
    except OSError:
        return False
    return recorded == source_fingerprint(root)


def build_oracle(root, output=None):
    """Compile the vector generator against PinSketch.cpp, atomically.

    The binary is written to a temporary file in the same directory and renamed into place, so a
    run that starts while another is building can never exec a half-written oracle. Concurrent
    builders race only on the final rename, and both binaries are identical.
    """
    import tempfile

    native = source_dir(root)
    dest = output or ORACLE
    directory = os.path.dirname(os.path.abspath(dest))
    handle, temporary = tempfile.mkstemp(prefix=".oracle-", dir=directory)
    os.close(handle)
    cmd = [
        "g++",
        "-O2",
        "-I",
        native,
        "-o",
        temporary,
        os.path.join(HERE, "oracle.cpp"),
        os.path.join(native, "PinSketch.cpp"),
    ]
    built = subprocess.run(cmd, capture_output=True, text=True)
    if built.returncode:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        sys.exit(f"oracle did not compile:\n{built.stderr}")
    os.chmod(temporary, 0o755)
    os.replace(temporary, dest)
    try:
        Path(stamp_path(dest)).write_text(source_fingerprint(root) + "\n", encoding="utf-8")
    except OSError:
        pass
    return dest


def ensure_oracle(root):
    """The compiled oracle, rebuilt only when its source hash or the binary changed."""
    if oracle_is_current(root):
        return ORACLE
    return build_oracle(root)


class Oracle:
    def __init__(self):
        if not os.path.exists(ORACLE):
            sys.exit(f"oracle not built - see the docstring in {__file__}")
        self.proc = subprocess.Popen(
            [ORACLE],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            bufsize=1,
        )

    def ask(self, line):
        self.proc.stdin.write(line + "\n")
        self.proc.stdin.flush()
        return self.proc.stdout.readline().strip()

    def close(self):
        self.proc.stdin.close()
        self.proc.wait()


failures = []
checks = 0


def check(name, got, want):
    global checks
    checks += 1
    if got == want:
        return
    failures.append(name)
    print(f"  FAIL  {name}\n        python {got!r}\n        c++    {want!r}")


def decoded_str(elements):
    return "fail" if elements is None else " ".join(str(e) for e in elements)


def check_field(oracle, rng):
    print("field arithmetic against the C++")
    values = [1, 2, 3, 0x80000000, 0xFFFFFFFF] + [
        rng.getrandbits(32) for _ in range(40)
    ]
    for a in values:
        for b in values[:8]:
            check(f"mul({a},{b})", str(pinsketch.mul(a, b)), oracle.ask(f"mul {a} {b}"))
        if a:
            check(f"inv({a})", str(pinsketch.inv(a)), oracle.ask(f"inv {a}"))
    print(f"  {checks} field checks")


def check_sketches(oracle, rng):
    print("sketch bytes and decode against the C++")
    for cap in (1, 2, 4, 6, 8, 16, 32):
        for trial in range(12):
            # Sizes straddle the capacity so over-capacity behaviour is compared too, including
            # the ~1/c! misdecodes - those must agree, not merely both be "wrong".
            n = rng.randint(0, cap + 3)
            elements = [rng.getrandbits(32) or 1 for _ in range(n)]
            args = " ".join(str(e) for e in elements)

            s = pinsketch.Sketch(cap)
            for e in elements:
                s.add(e)
            check(
                f"cap={cap} n={n} bytes",
                s.serialize().hex(),
                oracle.ask(f"sketch {cap} {args}"),
            )
            check(
                f"cap={cap} n={n} decode",
                decoded_str(s.decode()),
                oracle.ask(f"decode {cap} {args}"),
            )


def check_differences(oracle, rng):
    print("symmetric difference against the C++")
    for cap in (2, 4, 8, 32):
        for trial in range(10):
            shared = [rng.getrandbits(32) or 1 for _ in range(rng.randint(0, 20))]
            only_a = [rng.getrandbits(32) or 1 for _ in range(rng.randint(0, cap + 2))]
            only_b = [rng.getrandbits(32) or 1 for _ in range(rng.randint(0, cap + 2))]

            a = pinsketch.Sketch(cap)
            for e in shared + only_a:
                a.add(e)
            b = pinsketch.Sketch(cap)
            for e in shared + only_b:
                b.add(e)
            a.merge(b)

            left = shared + only_a
            right = shared + only_b
            args = f"{len(left)} " + " ".join(str(e) for e in left + right)
            check(
                f"cap={cap} diff {len(only_a)}+{len(only_b)}",
                decoded_str(a.decode()),
                oracle.ask(f"diff {cap} {args}"),
            )


def check_truncation():
    """A capacity-c sketch must be a prefix of any larger one - what makes prefix streaming work."""
    print("truncation is exact")
    rng = random.Random(7)
    elements = [rng.getrandbits(32) or 1 for _ in range(20)]
    big = pinsketch.Sketch(32)
    for e in elements:
        big.add(e)
    for cap in (1, 2, 4, 8, 16):
        small = pinsketch.Sketch(cap)
        for e in elements:
            small.add(e)
        cut = big.copy()
        cut.truncate(cap)
        check(f"truncate to {cap}", cut.serialize().hex(), small.serialize().hex())


def check_identifiers():
    """SHA-256 derivations, pinned to literal values so a domain-string change fails loudly."""
    print("identifier derivation")
    import hashlib

    object_id = bytes(range(16))
    digest = hashlib.sha256(object_id).digest()
    check(
        "short id is the first non-zero big-endian word",
        sketchindex.short_id(object_id),
        int.from_bytes(digest[:4], "big"),
    )
    salted = hashlib.sha256(b"sfpp-ck-v3" + object_id).digest()
    check(
        "checksum contribution is 8 big-endian bytes",
        sketchindex.checksum_contribution(object_id),
        int.from_bytes(salted[:8], "big"),
    )
    check("empty object has no short id", sketchindex.short_id(b""), 0)
    check("counter 0 has no bucket", sketchindex.bucket_of(0), None)
    check("counter 1 is bucket 0", sketchindex.bucket_of(1), 0)
    check("counter 32 is bucket 0", sketchindex.bucket_of(32), 0)
    check("counter 33 is bucket 1", sketchindex.bucket_of(33), 1)
    check("bucket 1 covers 33..64", sketchindex.bucket_range(1), (33, 64))


def check_checksum_catches_collision():
    """The load-bearing property: a short-ID collision cancels in the sketch, not in the checksum."""
    print("a short-ID collision cancels in the sketch but not the checksum")
    a = BucketSummaryPair()
    check("colliding pair leaves an empty sketch", a.sketch_empty, True)
    check("colliding pair leaves a non-zero checksum", a.checksum_nonzero, True)


class BucketSummaryPair:
    def __init__(self):
        summary = sketchindex.BucketSummary(capacity=4)
        # Two distinct objects forced to the same short ID, with their own contributions.
        summary.add(0xDEADBEEF, 0x1111111111111111)
        summary.add(0xDEADBEEF, 0x2222222222222222)
        self.sketch_empty = summary.sketch().empty()
        self.checksum_nonzero = summary.checksum != 0


def main(argv=None):
    require = "--require" in (argv if argv is not None else sys.argv[1:])
    root = firmware_root()
    if root is None:
        # The vendored copy, so the check still runs. It is a weaker statement and says so: it
        # proves the transcription matches the C++ this repository carries, not the C++ the
        # firmware is currently building. --require does not make it stronger, it only refuses
        # to let the check be skipped.
        if not os.path.isfile(os.path.join(VENDORED, "PinSketch.cpp")):
            message = (
                "no firmware checkout and no vendored PinSketch, so the Python sketch cannot be "
                "diffed against the C++ it transcribes. Set MESHTASTIC_FIRMWARE_ROOT."
            )
            if require:
                sys.exit(f"FAIL: {message}")
            print(f"SKIP: {message}")
            return 0
        print(
            f"oracle: compiling against the vendored copy in {VENDORED}\n"
            "  NOTE: no firmware checkout reachable, so this proves the transcription matches the\n"
            "  copy in this repository, not the firmware's current source. Set "
            "MESHTASTIC_FIRMWARE_ROOT\n  to check against the firmware itself."
        )
    else:
        drift = check_vendored_matches(root)
        if drift:
            sys.exit("FAIL: " + "\n      ".join(drift))
        print(f"oracle: compiling against {root} (vendored copy matches)")
    build_oracle(root)

    rng = random.Random(20260816)
    oracle = Oracle()
    try:
        check_field(oracle, rng)
        check_sketches(oracle, rng)
        check_differences(oracle, rng)
    finally:
        oracle.close()
    check_truncation()
    check_identifiers()
    check_checksum_catches_collision()

    print(f"\n{checks - len(failures)}/{checks} checks passed")
    if failures:
        print("failed: " + ", ".join(failures[:10]))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
