import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
from threading import Event, Thread
import time


WITNESS = "obj/third_party/abseil-cpp/absl/base/base/cycleclock.o"
ARCHIVE = "electron-tree.tar.zst"
MANIFEST = "checkpoint.json"
NO_WORK = "ninja: no work to do."
MAX_COMPILE_PASSES = 3
REGENERATING = re.compile(r"(?m)^\[0/1\] Regenerating ninja files(?:\.\.\.)? *$")


def report(message):
    print(message, flush=True)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a") as output:
            print(f"- {message}", file=output)


@contextmanager
def measure_disk(path, phase):
    stopped = Event()
    baseline = shutil.disk_usage(path)
    lowest, highest = baseline.free, baseline.used
    last_reported = lowest
    print(f"{phase}: starting with {lowest} bytes free", flush=True)

    def sample():
        nonlocal lowest, highest, last_reported
        reading = shutil.disk_usage(path)
        if last_reported - reading.free >= 2 * 1024**3:
            print(f"{phase}: disk down to {reading.free} bytes free", flush=True)
            last_reported = reading.free
        lowest = min(lowest, reading.free)
        highest = max(highest, reading.used)

    def monitor():
        while not stopped.wait(5):
            sample()

    thread = Thread(target=monitor)
    thread.start()
    try:
        yield
    finally:
        stopped.set()
        thread.join()
        sample()
        report(f"{phase}: minimum sampled free {lowest} bytes, peak sampled used {highest} bytes")


def checked(command, **kwargs):
    return subprocess.run(command, check=True, text=True, **kwargs)


def pipe(producer, consumer):
    with subprocess.Popen(producer, stdout=subprocess.PIPE) as left:
        with left.stdout:
            right = subprocess.run(consumer, stdin=left.stdout)
        failed = left.wait()
        right.check_returncode()
        if failed:
            raise subprocess.CalledProcessError(failed, producer)


def sha256(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def patches_key(source, version):
    electron = source / "pixel/electron"
    inputs = [*sorted((electron / "patches").glob("*.patch")),
              electron / "scripts/build.sh", electron / "scripts/finish.sh"]
    digest = hashlib.sha256(f"{version}\n".encode())
    for file in inputs:
        digest.update(file.name.encode() + b"\0")
        digest.update(file.read_bytes())
    return digest.hexdigest()[:16]


def split_at(script, boundary):
    if script.count(boundary) != 1:
        raise ValueError(f"Unexpected pinned build script: {boundary.strip()}")
    return script.split(boundary, 1)


class Build:
    def __init__(self, temp, source):
        self.temp = temp.resolve()
        self.source = source.resolve()
        self.stock = self.source / "pixel/electron/scripts/build.sh"
        self.state = self.temp / "website-copy-electron-state"
        self.work = self.state / "build"
        self.out = self.state / "out"
        self.chromium = self.work / "electron/src"
        self.ninja = self.chromium / "third_party/ninja/ninja"
        self.build_dir = "out/linux-x64"
        self.transfer_in = self.temp / "website-copy-checkpoint-in"
        self.transfer_out = self.temp / "website-copy-checkpoint-out"
        self.identity = {
            "run": os.environ["GITHUB_RUN_ID"],
            "source": os.environ["BUILD_SOURCE_SHA"],
            "patches": os.environ["PATCHES_KEY"],
            "version": os.environ["ELECTRON_VERSION"],
            "state_path": str(self.state),
        }
        self.env = os.environ | {
            "ELECTRON_BUILD_DIR": str(self.work),
            "GN_BUILD_TYPE": "release",
            "SKIP_BUILD_DEPS": "0",
            "NINJA_STATUS": "[%f/%t] ",
        }
        self.ninja_env = self.env | {
            "PATH": f"{self.work / 'depot_tools'}:{self.env['PATH']}",
            "DEPOT_TOOLS_UPDATE": "0",
            "CHROMIUM_BUILDTOOLS_PATH": str(self.chromium / "buildtools"),
        }

    def verify(self):
        if (platform.system(), platform.machine()) != ("Linux", "x86_64"):
            raise ValueError("This workflow requires a Linux x86-64 runner")
        checked(["git", "diff", "--quiet", "HEAD"], cwd=self.source)
        revision = checked(["git", "rev-parse", "HEAD"], cwd=self.source, capture_output=True).stdout.strip()
        key = patches_key(self.source, self.identity["version"])
        version = json.loads((self.source / "pixel/packages/pixel/package.json").read_text())["config"]["electron"]
        if (revision, key, version) != (self.identity["source"], self.identity["patches"], self.identity["version"]):
            raise ValueError("Checkout does not match the pinned source, patches and Electron version")
        if shutil.disk_usage(self.temp).free < 100_000_000_000:
            raise ValueError("Less than 100 GB available on the build filesystem after cleanup")
        report(f"Build source {revision}; Electron {version}; patches {key}; initial free {shutil.disk_usage(self.temp).free} bytes")

    def shell(self, program):
        checked(["bash", "-c", program, self.stock, self.identity["version"], self.out, "linux-x64"], env=self.ninja_env)

    def stock_phases(self):
        script = self.stock.read_text()
        initial, _ = split_at(script, '\necho "== disk before =="\n')
        prepare, targets = split_at(script, '\necho "== ninja (this is the long part) =="\n')
        before_compile, package = split_at(targets, '"$NINJA" -C "$BUILD" electron\n')
        if before_compile or not package.startswith('"$NINJA" -C "$BUILD" electron:electron_dist_zip\n'):
            raise ValueError("Unexpected pinned Ninja targets")
        apt_start = 'if [ "$HOST" = linux-x64 ] && [ "${SKIP_BUILD_DEPS:-0}" != "1" ]; then\n'
        _, after_apt_start = split_at(script, apt_start)
        apt, _ = split_at(after_apt_start, 'if [ "$PLATFORM" = linux-arm64 ]; then\n')
        ninja_setup = '\ncd "$WORK/electron/src"\nNINJA="$PWD/third_party/ninja/ninja"\nBUILD="out/$PLATFORM"\n'
        return prepare, initial + "\n" + apt_start + apt, initial + ninja_setup + package

    def ninja_command(self, *args):
        return [self.ninja, "-C", self.build_dir, *args]

    def run_ninja(self, *args, capture_output=False):
        capture = {"stdout": subprocess.PIPE, "stderr": subprocess.STDOUT} if capture_output else {}
        return checked(self.ninja_command(*args), cwd=self.chromium, env=self.ninja_env, **capture).stdout

    def refresh_manifest_after_compile(self):
        output = self.run_ninja("-n", "build.ninja", capture_output=True)
        if NO_WORK in output.splitlines():
            return
        if not REGENERATING.search(output):
            raise ValueError(f"Unexpected Ninja manifest dry-run:\n{output}")
        report("Refreshing the GN-generated Ninja manifest before checkpointing")
        self.run_ninja("build.ninja")
        output = self.run_ninja("-n", "build.ninja", capture_output=True)
        if NO_WORK not in output.splitlines():
            raise ValueError(f"Ninja manifest is still dirty after regeneration:\n{output}")

    def remaining(self, *, explain=False):
        args = ("-n", "-d", "explain") if explain else ("-n",)
        output = self.run_ninja(*args, "electron", capture_output=True)
        if REGENERATING.search(output):
            raise ValueError(f"Cannot count Ninja work while the manifest needs regeneration:\n{output}")
        queued = len(re.findall(r"(?m)^\[\d+/\d+\]", output))
        if not queued and NO_WORK not in output.splitlines():
            raise ValueError(f"Unexpected Ninja dry-run:\n{output}")
        if explain and queued:
            reasons = [line for line in output.splitlines() if line.startswith("ninja explain: ")]
            if reasons:
                print("Ninja dry-run reasons (up to eight):\n" + "\n".join(reasons[:8]), flush=True)
        return queued

    def verify_witness(self):
        output = self.run_ninja("-n", "-d", "explain", WITNESS, capture_output=True)
        if NO_WORK not in output.splitlines():
            raise ValueError(f"Previously compiled object needs rebuilding:\n{output}")

    def prepare(self):
        self.state.mkdir()
        self.shell(self.stock_phases()[0])
        self.run_ninja(WITNESS)
        self.verify_witness()

    def compile(self):
        before = queued = self.remaining()
        deadline = int(os.environ["COMPILE_DEADLINE"])
        state = "partial"
        for attempt in range(1, MAX_COMPILE_PASSES + 1):
            budget = int(deadline - time.time())
            if budget <= 0:
                if attempt == 1:
                    raise ValueError("Build slice has no compile time left after restore")
                break
            print(f"Ninja pass {attempt}: {queued} steps queued, {budget} seconds left in this slice", flush=True)
            command = ["timeout", "--foreground", "--kill-after=5m", "--signal=INT", f"{budget}s", *self.ninja_command("electron")]
            code = subprocess.run(command, cwd=self.chromium, env=self.ninja_env).returncode
            if code not in (0, 124):
                raise subprocess.CalledProcessError(code, command)
            self.refresh_manifest_after_compile()
            self.verify_witness()
            queued = self.remaining(explain=code == 0)
            if code == 124:
                break
            if queued == 0:
                state = "built"
                break
            report(f"Ninja pass {attempt} exited successfully, but the current manifest still queues {queued} steps")
        else:
            raise ValueError(f"Ninja did not converge after {MAX_COMPILE_PASSES} successful passes ({queued} steps still queued)")

        if state == "partial":
            if queued >= before:
                raise ValueError(f"Ninja timed out without reducing the remaining work ({before} → {queued})")
            report(f"Ninja paused at the slice deadline: {before} → {queued} queued steps")
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            print(f"state={state}", file=output)

    def save(self, status):
        self.verify_witness()
        remaining = self.remaining()
        if status == "built" and remaining != 0:
            raise ValueError(f"Cannot save a built checkpoint with {remaining} steps queued")
        self.transfer_out.mkdir()
        archive = self.transfer_out / ARCHIVE
        pipe(
            ["tar", "--format=posix", "--sparse", "-C", self.state, "-cf", "-", "build", "out"],
            ["zstd", "-T0", "-3", "-o", archive],
        )
        manifest = {"identity": self.identity, "status": status, "remaining": remaining, "sha256": sha256(archive)}
        (self.transfer_out / MANIFEST).write_text(json.dumps(manifest) + "\n")
        report(f"Saved a {archive.stat().st_size}-byte checkpoint ({status}, {remaining} Ninja steps queued)")

    def restore(self, mode):
        archive = self.transfer_in / ARCHIVE
        manifest = json.loads((self.transfer_in / MANIFEST).read_text())
        valid_statuses = {"built"} if mode == "package" else {"prepared", "partial"}
        if manifest["identity"] != self.identity or manifest["status"] not in valid_statuses:
            raise ValueError("Checkpoint does not match this run, checkout, filesystem path or stage")
        if sha256(archive) != manifest["sha256"]:
            raise ValueError("Checkpoint SHA-256 mismatch")
        self.state.mkdir()
        pipe(["zstd", "-dc", archive], ["tar", "--no-same-owner", "-xf", "-", "-C", self.state])
        report(f"Checkpoint extracted with archive still present; free disk {shutil.disk_usage(self.temp).free} bytes")
        archive.unlink()
        self.shell(self.stock_phases()[1])
        self.verify_witness()
        remaining = self.remaining()
        if remaining != manifest["remaining"]:
            raise ValueError(f"Checkpoint changed the Ninja plan: {manifest['remaining']} → {remaining} queued steps")
        report(f"Restored {manifest['status']} checkpoint: compiled object is up to date, {remaining} Ninja steps queued")

    def package(self):
        self.shell(self.stock_phases()[2])
        checked(["sha256sum", "--check", "SHASUMS256.txt"], cwd=self.out)


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("verify", "prepare", "compile", "package"):
        commands.add_parser(name)
    commands.add_parser("save").add_argument("status", choices=("prepared", "partial", "built"))
    commands.add_parser("restore").add_argument("mode", choices=("compile", "package"))
    args = parser.parse_args()
    build = Build(Path(os.environ["RUNNER_TEMP"]), Path("build-source"))
    values = [v for k, v in vars(args).items() if k != "command"]
    with measure_disk(build.temp, args.command):
        getattr(build, args.command)(*values)


if __name__ == "__main__":
    main()
