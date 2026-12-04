"""Run on a native Linux Docker host with an ext4 scratch directory and a local Python image.

Example: python3 tests/integration/linux_ext4_bind.py --scratch /var/tmp --image python:3.11-slim
The test creates synthetic projects. The container receives only these fixtures.
"""

import argparse
from contextlib import ExitStack, contextmanager
import hashlib
import json
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
import tempfile


SOURCE = Path(__file__).resolve().parents[2]
RUNTIME = ".aiwf/bin/ai_workflow.py"
FIRST, SECOND = Path("/repo-a"), Path("/repo-b")
TOPOLOGY = """
import json, os, sys
from pathlib import Path
p = Path(sys.argv[1])
fd = os.open(p, os.O_DIRECTORY)
mount_id = next(line.split()[1] for line in Path(f'/proc/self/fdinfo/{fd}').read_text().splitlines()
                if line.startswith('mnt_id:'))
rows = Path('/proc/self/mountinfo').read_bytes().decode(errors='surrogateescape').split('\\n')
row = next(line for line in rows if line.startswith(mount_id + ' '))
pre, post = row.split(' - ', 1)
print(json.dumps(dict(path=str(p), namespace=os.readlink('/proc/self/ns/mnt'), mount_id=mount_id,
                      fsroot=pre.split(' ')[3], target=pre.split(' ')[4], fstype=post.split(' ')[0],
                      dev=os.fstat(fd).st_dev, ino=os.fstat(fd).st_ino)))
"""
GATED_CLI = """
import os, sys
print('ready', flush=True)
if sys.stdin.readline().strip() != 'start':
    sys.exit(1)
os.execv(sys.executable, [sys.executable, '-B', *sys.argv[1:]])
"""
HOLDER = """
import sys
from pathlib import Path
root = Path(sys.argv[1])
sys.path.insert(0, str(root / '.aiwf/bin'))
from lib.workflow_lock import workflow_lock
with workflow_lock(root, writer=True, operation='integration-holder'):
    print('ready', flush=True)
    sys.stdin.readline()
"""
CRASH = """
import os, sys
from pathlib import Path
root = Path(sys.argv[1])
sys.path.insert(0, str(root / '.aiwf/bin'))
import ai_workflow as runtime
rewrite = runtime._rewrite_task_metadata_file
def stop_after_metadata(*args, **kwargs):
    rewrite(*args, **kwargs)
    os._exit(83)
runtime._rewrite_task_metadata_file = stop_after_metadata
sys.exit(runtime.main(['--repo-root', str(root), 'mutate', 'record', '--path', sys.argv[2],
                       '--kind', 'validation', '--result', 'pass', '--command', 'interrupted']))
"""


def run(command, expected=0):
    p = subprocess.run(command, capture_output=True, text=True, timeout=45)
    assert p.returncode == expected, (p.args, p.returncode, p.stdout, p.stderr)
    return p.stdout


def project(root):
    shutil.copytree(SOURCE / ".aiwf/bin", root / ".aiwf/bin", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy2(SOURCE / ".aiwf/config.yaml", root / ".aiwf/config.yaml")
    shutil.copy2(SOURCE / "aiwf", root / "aiwf")
    return root


@contextmanager
def container(image, mounts):
    args = ["docker", "run", "--rm", "--pull=never", "--detach", "--read-only",
            "--network=none", "--cap-drop=ALL", "--security-opt=no-new-privileges",
            "--env", "TZ=UTC", "--user", f"{os.getuid()}:{os.getgid()}"]
    for src, dst in mounts:
        args.extend(["--mount", f"type=bind,src={src},dst={dst}"])
    cid = run([*args, image, "python3", "-c", "import time; time.sleep(300)"]).strip()
    try:
        yield ["docker", "exec", "-i", cid, "python3", "-B"]
    finally:
        run(["docker", "stop", "--time", "1", cid])


def cli(root, *args):
    return [str(root / RUNTIME), "--repo-root", str(root), *args]


@contextmanager
def ready_process(command):
    proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        readable, _, _ = select.select([proc.stdout], [], [], 30)
        assert readable and proc.stdout.readline().strip() == "ready", command
        yield proc
    finally:
        if proc.poll() is None:
            proc.stdin.close()
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        proc.stdout.close()


def simultaneous(commands):
    with ExitStack() as stack:
        processes = [stack.enter_context(ready_process([*python, "-c", GATED_CLI, *args]))
                     for python, args in commands]
        for proc in processes:
            proc.stdin.write("start\n")
            proc.stdin.flush()
        for proc in processes:
            stdout, _ = proc.communicate(timeout=30)
            assert proc.returncode == 0, (proc.args, proc.returncode, stdout)


def reject(python, args, code, reason=None):
    reply = json.loads(run([*python, *args], expected=2))
    assert reply["diagnostics"][0]["code"] == code and reply["mutation_state"] == "not_applied", reply
    if reason:
        assert reason in reply["diagnostics"][0]["message"], reply
    return reply


def qualify(scratch, image):
    repo = project(scratch / "repo")
    independent = project(scratch / "independent")
    # A separate repo maps its records to the inside of the partial mount.
    owner = project(scratch / "owner")
    (owner / ".aiwf/config.yaml").write_text("aiwf_layout_version: 2\nrecord_root: legacy/docs\n")
    legacy = owner / "legacy"
    legacy.mkdir()
    host = [sys.executable, "-B"]
    run([*host, *cli(owner, "new-task", "owned")])
    day_before = sorted((legacy / "docs").rglob("*"))
    (repo / ".aiwf/records").mkdir()
    (repo / ".aiwf/events").mkdir()
    foreign = independent / ".aiwf/records"
    foreign.mkdir()
    foreign_events = independent / ".aiwf/events"
    foreign_events.mkdir()
    mounts = [(repo, FIRST), (repo, SECOND), (legacy, "/partial"), (repo, "/nested"),
              (foreign, "/nested/.aiwf/records"), (repo, "/shared-events"),
              (foreign_events, "/shared-events/.aiwf/events"), (independent, "/unrelated\rbind")]
    with container(image, mounts) as guest:
        print("Python host:", sys.version.split()[0], "container:", run([*guest, "--version"]).strip(), flush=True)
        unrelated = json.loads(run([*guest, "-c", TOPOLOGY, "/unrelated\rbind"]))
        assert unrelated["fstype"] == "ext4" and unrelated["target"] == "/unrelated\rbind"
        print("Unrelated mount with a literal CR:", json.dumps(unrelated["target"]), flush=True)
        views = [json.loads(run([*python, "-c", TOPOLOGY, str(path)]))
                 for python, path in [(host, repo), (guest, FIRST), (guest, SECOND)]]
        print(json.dumps(views, indent=2), flush=True)
        direct, a, b = views
        assert all(view["fstype"] == "ext4" for view in views) and direct["fsroot"] == "/"
        assert direct["namespace"] != a["namespace"] == b["namespace"]
        assert a["fsroot"] == b["fsroot"] != "/" and a["mount_id"] != b["mount_id"]
        assert a["target"] == str(FIRST) and b["target"] == str(SECOND)
        assert len({(v["dev"], v["ino"]) for v in views}) == 1

        path = json.loads(run([*host, *cli(repo, "mutate", "new-task", "host_first")]))["target"]
        run([*guest, *cli(FIRST, "new-task", "guest_second")])
        assert 'workflow_phase: "finalized"' not in (repo / path / "task.md").read_text()
        simultaneous([(host, cli(repo, "new-task", "host_parallel")),
                      (guest, cli(SECOND, "mutate", "new-task", "guest_parallel"))])
        day = (repo / path).parent
        tasks = [p.name for p in day.iterdir() if p.is_dir()]
        index = (day / "index.md").read_text()
        assert len(tasks) == len({p[:3] for p in tasks}) == 4
        assert all(index.count(p) == 1 for p in tasks)
        print("AC01-04 passed (native and bind-mounted creates, four unique indexed IDs)", flush=True)

        with ready_process([*guest, "-c", HOLDER, str(FIRST)]):
            run([*host, *cli(independent, "new-task", "independent")])
            reject(guest, cli(SECOND, "mutate", "new-task", "waited"), "AIWF-LOCK-BUSY")
        run([*guest, *cli(SECOND, "new-task", "waited")])
        print("AC05, AC07-08 passed (second bind timed out under the first bind's lease;"
              " independent repository wrote while held; second bind wrote after release)", flush=True)

        commands = []
        for i, (python, root) in enumerate([(host, repo), (guest, FIRST), (guest, SECOND)] * 2):
            commands.append((python, cli(root, "mutate", "record", "--path", path, "--kind", "validation",
                                         "--result", "pass", "--command", f"parallel-{i}")))
        simultaneous(commands)
        local_log = repo / path / ".aiwf/events.jsonl"
        global_log = repo / ".aiwf/events/events.jsonl"
        assert local_log.read_bytes() == global_log.read_bytes()
        events = [json.loads(row) for row in local_log.read_text().splitlines()]
        assert sorted(e["command"] for e in events) == sorted(f"parallel-{i}" for i in range(len(commands)))
        print("AC06 passed (six distinct records, identical local/global projections)", flush=True)

        reject(guest, [str(FIRST / RUNTIME), "--repo-root", "/partial", "mutate", "new-task", "foreign"],
               "AIWF-LOCK-UNSUPPORTED", "ambiguous_storage_owner")
        assert day_before == sorted((legacy / "docs").rglob("*"))
        reject(guest, cli(Path("/nested"), "mutate", "new-task", "foreign"),
               "AIWF-LOCK-UNSUPPORTED", "nested_storage_mount")
        assert not list((foreign / day.name).glob("*foreign*"))
        reject(guest, cli(Path("/shared-events"), "mutate", "new-task", "foreign"),
               "AIWF-LOCK-UNSUPPORTED", "nested_storage_mount")
        assert not list(foreign_events.iterdir())
        print("AC10-12 passed (partial legacy root and independently mounted shared records/events refused)", flush=True)

        index_alias = scratch / "shared-index"
        os.link(day / "index.md", index_alias)
        reject(guest, cli(FIRST, "mutate", "new-task", "bad_index"), "AIWF-LOCK-UNSUPPORTED", "unsafe_storage_path")
        index_alias.unlink()
        profile = repo / ".aiwf/metadata.current"
        profile.symlink_to("external-profile")
        reject(guest, cli(SECOND, "mutate", "record", "--path", path, "--kind", "fix", "--summary", "bad profile"),
               "AIWF-LOCK-UNSUPPORTED", "unsafe_storage_path")
        profile.unlink()
        print("AC13 passed (hardlinked index and symlinked profile refused)", flush=True)

        run([*guest, "-c", CRASH, str(FIRST), path], expected=83)
        marker = repo / ".aiwf-mutation-pending"
        tracked = [marker, local_log, global_log, day / "index.md", repo / path / "task.md"]
        preserved = {p: p.read_bytes() for p in tracked}
        assert json.loads(preserved[marker]) == {"version": 1, "operation": "record", "target": path}
        for python, root in [(guest, SECOND), (host, repo)]:
            refused = reject(python, cli(root, "mutate", "new-task", "retry"), "AIWF-RECOVERY-REQUIRED")
            assert refused["requires_reconciliation"]
        assert preserved == {p: p.read_bytes() for p in tracked}
        print("AC09 passed (writer exited 83 after metadata write; the other bind and host both reported"
              " recovery required and preserved the marker, metadata, index and event bytes)", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scratch", type=Path, default=Path(tempfile.gettempdir()))
    parser.add_argument("--image", default="python:3.11-slim", help="Locally available Python 3.10+ Docker image")
    options = parser.parse_args()
    if sys.platform != "linux" or not __debug__:
        parser.error("Use a Linux host with Python assertions enabled")
    for name in list(os.environ):
        if name.startswith("AIWF_"):
            del os.environ[name]
    os.environ["TZ"] = "UTC"
    print("Host:", os.uname().release, os.uname().machine,
          "Docker Engine:", run(["docker", "version", "--format", "{{.Server.Version}}"]).strip(),
          "image:", run(["docker", "image", "inspect", "--format", "{{.Id}}", options.image]).strip(), flush=True)
    for name in (".aiwf/bin/lib/workflow_lock.py", RUNTIME):
        print(name, "SHA256", hashlib.sha256((SOURCE / name).read_bytes()).hexdigest(), flush=True)
    with tempfile.TemporaryDirectory(prefix="aiwf-bind-", dir=options.scratch.resolve()) as temp:
        qualify(Path(temp), options.image)
