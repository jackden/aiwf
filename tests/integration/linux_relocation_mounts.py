"""Test legacy migration on actual same-device Linux mounts using local Docker.

Run: python3 tests/integration/linux_relocation_mounts.py --image python:3.11-slim
The image must already be present. Fixtures live in a disposable Docker volume.
"""

import argparse
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


CASES = ("different_parents", "source_mountpoint", "same_mount")
DATE = "ai_20260610"


def seed():
    for case in CASES:
        root = Path("/data") / case
        source = root / "docs" / DATE
        source.mkdir(parents=True)
        (root / "docs/workflow_protocol.md").write_text("first move\n")
        (source / "index.md").write_text("preserve this history\n")
    shared = Path("/data/other")
    shared.mkdir()
    (shared / "index.md").write_text("mounted history\n")


def mount_identity(path):
    fd = os.open(path, os.O_PATH)
    try:
        info = Path(f"/proc/self/fdinfo/{fd}").read_text()
        mount, = [line.split()[1] for line in info.splitlines() if line.startswith("mnt_id:")]
        return os.fstat(fd).st_dev, mount
    finally:
        os.close(fd)


def snapshot(root):
    entries = {}
    for path in (root, *root.rglob("*")):
        info = path.lstat()
        digest = None if path.is_dir() else hashlib.sha256(path.read_bytes()).hexdigest()
        entries[path.relative_to(root)] = (info.st_ino, info.st_mode, info.st_mtime_ns, digest)
    return entries


def verify(case):
    root = Path("/target")
    prefix = [sys.executable, "-B", "/pkg/.aiwf/bin/ai_workflow.py", "--repo-root", str(root)]
    record_parent = root / ".aiwf/records"
    while not record_parent.exists():
        record_parent = record_parent.parent
    source_parent, source, destination = [mount_identity(path) for path in
                                          (root / "docs", root / "docs" / DATE, record_parent)]
    assert source_parent[0] == source[0] == destination[0]
    assert (source_parent[1] != destination[1]) == (case == "different_parents")
    assert (source_parent[1] != source[1]) == (case == "source_mountpoint")
    print(case, "device and mount IDs (source parent, source, destination parent):",
          source_parent, source, destination, flush=True)
    before = snapshot(root)
    commands = [
        ["relocate", "--legacy-docs", "--dry-run"],
        *[["upgrade", "--source", "/pkg", "--migrate-legacy-docs", mode]
          for mode in ("--check", "--dry-run")],
        ["relocate", "--legacy-docs", "--apply"],
    ]
    if case != "same_mount":
        commands.append(["upgrade", "--apply", "--source", "/pkg", "--migrate-legacy-docs"])
    for args in commands:
        result = subprocess.run([*prefix, *args], capture_output=True, text=True, timeout=60)
        output = result.stdout + result.stderr
        if case == "same_mount":
            assert result.returncode == 0, (args, output)
            if "--apply" in args:
                assert (root / ".aiwf/docs/workflow_protocol.md").read_text() == "first move\n"
                assert (root / ".aiwf/records" / DATE / "index.md").read_text() == "preserve this history\n"
                continue
        else:
            reason = "same Linux mount" if case == "different_parents" else "source is a mount point"
            assert result.returncode == 2 and reason in output, (args, output)
            assert f"docs/{DATE} -> .aiwf/records/{DATE}" in output, (args, output)
        assert snapshot(root) == before, args
    print(f"{case}: {len(commands)} commands passed", flush=True)


def stage_package(package, project=None):
    if project is None:
        project = Path(__file__).resolve().parents[2]
    for name in ("bin", "docs", "templates"):
        shutil.copytree(project / ".aiwf" / name, package / ".aiwf" / name,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "knowledge"))
    shutil.copy2(project / ".aiwf/config.yaml", package / ".aiwf")
    shutil.copy2(project / "aiwf", package / "aiwf")


def run_docker(image):
    with tempfile.TemporaryDirectory(prefix="aiwf-relocation-") as tmp:
        package = Path(tmp)
        stage_package(package)
        shutil.copy2(__file__, package / "fixture.py")
        base = ["docker", "run", "--rm", "--pull=never", "--network=none", "--read-only", "--cap-drop=ALL",
                "--security-opt=no-new-privileges", "--mount", f"type=bind,src={package},dst=/pkg,readonly"]
        volume = subprocess.check_output(["docker", "volume", "create"], text=True).strip()
        try:
            mount = f"type=volume,src={volume},volume-nocopy"
            child = [image, "python3", "-B", "/pkg/fixture.py"]
            subprocess.run([*base, "--mount", f"{mount},dst=/data", *child, "--seed"], check=True)
            for case in CASES:
                args = [*base, "--mount", f"{mount},volume-subpath={case},dst=/target"]
                if case != "same_mount":
                    destination = "/target/.aiwf/records" if case == "different_parents" else f"/target/docs/{DATE}"
                    args += ["--mount", f"{mount},volume-subpath=other,dst={destination}"]
                subprocess.run([*args, *child, "--verify", case], check=True)
        finally:
            subprocess.run(["docker", "volume", "rm", volume], check=True, stdout=subprocess.DEVNULL)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", default="python:3.11-slim")
    parser.add_argument("--seed", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--verify", choices=CASES, help=argparse.SUPPRESS)
    options = parser.parse_args()
    if not __debug__:
        parser.error("run with assertions enabled")
    if options.seed:
        seed()
    elif options.verify:
        verify(options.verify)
    else:
        run_docker(options.image)
