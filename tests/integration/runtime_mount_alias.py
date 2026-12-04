"""Exercise Runtime ownership in a Linux Docker Engine using only a disposable volume.

Run: python3 tests/integration/runtime_mount_alias.py --image python:3.11-slim
Requires an ext4-backed Docker volume, volume-subpath support and a locally cached Python image.
"""

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import uuid


SCRIPT = Path(".aiwf/bin/ai_workflow.py")
OVERLAYS = {"main-file": SCRIPT.as_posix(), "runtime-bin": ".aiwf/bin", "aiwf-dir": ".aiwf", "imports": ".aiwf/bin/lib"}


def run_in_engine(image):
    source = Path(__file__).resolve().parents[2]
    contents = io.BytesIO()
    with tarfile.open(fileobj=contents, mode="w:gz") as archive:
        inputs = [Path("aiwf"), Path(".aiwf/config.yaml"), *sorted((source / ".aiwf/bin").rglob("*.py"))]
        for repo in ("project", "copy"):
            for entry in inputs:
                relative = entry.relative_to(source) if entry.is_absolute() else entry
                archive.add(source / relative, arcname=f"{repo}/{relative}")
        archive.add(__file__, arcname="runner/probe.py")
    volume = "aiwf-runtime-alias-" + uuid.uuid4().hex
    base = ["docker", "run", "--rm", "--pull=never", "--read-only", "--network=none",
            "--cap-drop=ALL", "--security-opt=no-new-privileges"]
    subprocess.run(["docker", "volume", "create", volume], check=True, stdout=subprocess.DEVNULL)
    try:
        subprocess.run([*base, "-i", "--mount", f"type=volume,src={volume},dst=/fixture", image, "sh", "-ec",
                        "tar --no-same-owner -xzf - -C /fixture && mkdir /fixture/project/product /fixture/copy/product"],
                       input=contents.getvalue(), check=True, timeout=60)
        mounts = [("project", "/a"), ("project", "/b"), ("copy", "/copy"), ("runner", "/runner"),
                  ("copy", "/foreign-file"), ("project/" + str(SCRIPT), "/foreign-file/" + str(SCRIPT)),
                  ("project", "/other-product"), ("copy/product", "/other-product/product")]
        # Bind the same underlying entry into its usual position. Root and
        # script inode equality alone cannot detect this extra mount.
        for view, relative in OVERLAYS.items():
            mounts.extend([("project", "/" + view), ("project/" + relative, f"/{view}/{relative}")])
        args = base.copy()
        for subpath, dest in mounts:
            args.extend(["--mount", f"type=volume,src={volume},volume-subpath={subpath},dst={dest}"])
        subprocess.run([*args, image, "python3", "-B", "/runner/probe.py", "--worker"], check=True, timeout=150)
    finally:
        subprocess.run(["docker", "volume", "rm", volume], check=True, stdout=subprocess.DEVNULL)


def state(root):
    snapshot = {}
    for path in [root, *root.rglob("*")]:
        key = path.relative_to(root).as_posix()
        digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
        snapshot[key] = (path.stat().st_mtime_ns, digest)
    return snapshot


def invoke(source, bound, *args):
    proc = subprocess.run([str(source / "aiwf"), "--repo-root", str(bound), *args], cwd=bound,
                          env={**os.environ, "AIWF_PYTHON": sys.executable},
                          capture_output=True, text=True, timeout=20)
    return proc.returncode, json.loads(proc.stdout)


def run_probe():
    a, b, copy = Path("/a"), Path("/b"), Path("/copy")
    rows = [line.split(" - ", 1) for line in Path("/proc/self/mountinfo").read_bytes().decode().split("\n") if line]
    mounts = {left.split(" ")[4]: (left.split(" ")[0], left.split(" ")[3], right.split(" ")[0])
              for left, right in rows}
    for view in (a, b):
        assert mounts[str(view)][1] != "/" and mounts[str(view)][2] == "ext4", mounts[str(view)]
    assert a.samefile(b) and not a.samefile(copy)
    assert mounts[str(a)][0] != mounts[str(b)][0]
    print("ext4 mounts", mounts[str(a)], mounts[str(b)], "repo device/inode", a.stat().st_dev, a.stat().st_ino)
    print("workflow_lock.py SHA256", hashlib.sha256((a / ".aiwf/bin/lib/workflow_lock.py").read_bytes()).hexdigest())
    print("ai_workflow.py SHA256", hashlib.sha256((a / SCRIPT).read_bytes()).hexdigest())
    contexts, ids = [], []
    for index, (source, bound) in enumerate(((a, b), (b, a), (Path("/other-product"), b))):
        rc, reply = invoke(source, bound, "query", "context", "--full-workflow")
        assert rc == 0, reply
        contexts.append(reply["result"])
        rc, receipt = invoke(source, bound, "mutate", "new-task", f"alias_{index}")
        assert rc == 0 and receipt["mutation_state"] == "applied", receipt
        path = Path(receipt["target"])
        assert not path.is_absolute() and (bound / path / "task.md").is_file()
        ids.append(path.name[:3])
    assert contexts[0] == contexts[1] == contexts[2] and ids == ["001", "002", "003"]
    print("A/B and B/A context and mutations passed; unrelated product mount accepted; IDs", ids)
    before = state(a), state(copy)
    for view in ["copy", "foreign-file", *OVERLAYS]:
        other = Path("/") / view
        if view in OVERLAYS:
            assert a.samefile(other) and (a / SCRIPT).samefile(other / SCRIPT)
            assert str(other / OVERLAYS[view]) in mounts
        if view == "foreign-file":
            assert not a.samefile(other) and (a / SCRIPT).samefile(other / SCRIPT)
        for source, bound in ((a, other), (other, a)):
            nested = view in OVERLAYS or (view == "foreign-file" and bound == other)
            rc, result = invoke(source, bound, "query", "context")
            assert rc == 2 and result["result"] is None, result
            assert result["error"]["code"] == ("AIWF-LOCK-UNSUPPORTED" if nested else "AIWF-QUERY-001"), result
            rc, receipt = invoke(source, bound, "mutate", "new-task", "rejected")
            assert rc == 2 and receipt["mutation_state"] == "not_applied", receipt
            diagnostic = receipt["diagnostics"][0]
            assert diagnostic["code"] == ("AIWF-LOCK-UNSUPPORTED" if nested else "AIWF-MUTATION-ERROR"), receipt
            if nested:
                assert "nested_storage_mount" in diagnostic["message"]
            assert before == (state(a), state(copy))
        print("Denied both directions with identical trees:", view)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", default="python:3.11-slim")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    options = parser.parse_args()
    if not __debug__:
        parser.error("Use Python with assertions enabled")
    if options.worker:
        run_probe()
    else:
        run_in_engine(options.image)
