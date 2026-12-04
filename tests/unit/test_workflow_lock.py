import concurrent.futures
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading

import pytest

from test_ai_workflow import REPO_ROOT, _prepare_finalize_ready_task, _snapshot_tree


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "synthetic"
    shutil.copytree(REPO_ROOT / ".aiwf/bin", root / ".aiwf/bin", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy2(REPO_ROOT / ".aiwf/config.yaml", root / ".aiwf/config.yaml")
    return root


def run(root, *argv, source=None):
    if source is None:
        command = [sys.executable, "-B", str(root / ".aiwf/bin/ai_workflow.py"), "--repo-root", str(root), *argv]
    else:
        command = [sys.executable, "-B", "-c", source, *argv]
    return subprocess.run(command, cwd=root, capture_output=True, text=True, timeout=20)


def create(root, name="task"):
    response = run(root, "mutate", "new-task", name)
    assert response.returncode == 0, response.stdout + response.stderr
    return json.loads(response.stdout)["target"]


def parallel(count, operation):
    start = threading.Barrier(count)

    def invoke(number):
        start.wait()
        return operation(number)

    with concurrent.futures.ThreadPoolExecutor(count) as pool:
        return list(pool.map(invoke, range(count)))


def test_native_and_structured_writers_serialize_ids_index_and_both_event_logs(project):
    root = project
    n = 8
    created = parallel(n, lambda i: run(root, *(("mutate",) if i % 2 else ()), "new-task", f"fixture_{i}"))
    assert [res.returncode for res in created] == [0] * n
    day, = (root / ".aiwf/records").iterdir()
    tasks = sorted(p.name for p in day.iterdir() if p.is_dir())
    assert len(tasks) == len({name[:3] for name in tasks}) == n
    index = (day / "index.md").read_text()
    assert all(index.count(name) == 1 for name in tasks)
    duplicates = parallel(4, lambda i: run(root, *(("mutate",) if i % 2 else ()), "new-task", "shared_name"))
    assert sorted(res.returncode for res in duplicates) == [0, 2, 2, 2]
    path = (day / tasks[0]).relative_to(root).as_posix()
    events = parallel(n, lambda i: run(root, *(("mutate",) if i % 2 else ()), "record", "--path", path,
                                       "--kind", "validation", "--result", "pass", "--command", f"check-{i}"))
    assert [res.returncode for res in events] == [0] * n
    local = (root / path / ".aiwf/events.jsonl").read_text().splitlines()
    global_log = (root / ".aiwf/events/events.jsonl").read_text().splitlines()
    assert local == global_log and len(local) == n
    assert {json.loads(line)["command"] for line in local} == {f"check-{i}" for i in range(n)}
    assert not (root / ".aiwf-mutation-pending").exists()


IMPORT = """import os, sys
from pathlib import Path
sys.path.insert(0, str(Path('.aiwf/bin').resolve()))
import ai_workflow as runtime
from lib import workflow_lock as locks
"""


def test_contended_read_and_write_timeout_then_unlock_without_artifacts(project):
    root = project
    path = create(root)
    baseline = _snapshot_tree(root)
    holder = subprocess.Popen([sys.executable, "-B", "-c", IMPORT + """
with locks.workflow_lock(Path.cwd(), writer=True, operation='holder'):
    print('locked', flush=True)
    sys.stdin.readline()
"""], cwd=root, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "locked"
        calls = [
            ["query", "check", "--path", path, "--finalize-ready"],
            ["mutate", "record", "--path", path, "--kind", "fix", "--summary", "test"],
        ]
        outcomes = parallel(2, lambda i: run(root, *calls[i]))
        assert all(p.returncode == 2 and "AIWF-LOCK-BUSY" in p.stdout for p in outcomes)
        assert json.loads(outcomes[0].stdout)["result"] is None
        assert json.loads(outcomes[1].stdout)["mutation_state"] == "not_applied"
    finally:
        holder.kill()
        holder.communicate(timeout=5)
    assert _snapshot_tree(root) == baseline
    assert run(root, "query", "inspect", "--path", path).returncode == 0
    assert _snapshot_tree(root) == baseline


@pytest.mark.parametrize("point", ["metadata", "local_event", "finalized_metadata", "finalized_index", "before_manifest"])
def test_crashed_writer_preserves_partial_evidence_and_blocks_restart(project, point):
    root = project
    path = create(root)
    if point.startswith("finalized") or point == "before_manifest":
        _prepare_finalize_ready_task(root, root / path)
        args = ["mutate", "finalize", "--path", path]
    else:
        args = ["mutate", "record", "--path", path, "--kind", "validation", "--result", "pass", "--command", "checked"]
    # Only the synthetic process is instrumented; the product has no fault-injection flags.
    child = IMPORT + """
point = sys.argv[1]
if point in {'metadata', 'finalized_metadata', 'finalized_index'}:
    fn = {'metadata': '_rewrite_task_metadata_file', 'finalized_metadata': '_finalize_task_metadata',
          'finalized_index': '_sync_index_entry_status'}[point]
    original = getattr(runtime, fn)
    def cut(*args, **kw):
        original(*args, **kw)
        os._exit(83)
    setattr(runtime, fn, cut)
elif point == 'local_event':
    original = Path.open
    def cut(self, mode='r', *args, **kw):
        if self == Path.cwd() / '.aiwf/events/events.jsonl' and mode == 'a':
            os._exit(83)
        return original(self, mode, *args, **kw)
    Path.open = cut
else:
    original = runtime._append_evidence_event
    def cut(root, task, event, **kw):
        if event.get('event_type') == 'finalize_success':
            os._exit(83)
        return original(root, task, event, **kw)
    runtime._append_evidence_event = cut
sys.exit(runtime.main(['--repo-root', str(Path.cwd()), *sys.argv[2:]]))
"""
    interrupted = run(root, point, *args, source=child)
    assert interrupted.returncode == 83, interrupted.stdout + interrupted.stderr
    marker = json.loads((root / ".aiwf-mutation-pending").read_text())
    assert marker == {"version": 1, "operation": args[1], "target": path}
    local_log = root / path / ".aiwf/events.jsonl"
    if point == "metadata":
        assert not local_log.exists()
    elif point == "local_event":
        assert local_log.exists() and not (root / ".aiwf/events/events.jsonl").exists()
    else:
        assert 'workflow_phase: "finalized"' in (root / path / "task.md").read_text()
        assert "finalize_success" not in local_log.read_text()
        assert ("status: Done" in (root / path).parent.joinpath("index.md").read_text()) == (point != "finalized_metadata")
    before = _snapshot_tree(root)
    rejected = run(root, "mutate", "new-task", "later")
    assert rejected.returncode == 2
    result = json.loads(rejected.stdout)
    assert result["mutation_state"] == "not_applied" and result["requires_reconciliation"]
    assert result["diagnostics"][0]["code"] == "AIWF-RECOVERY-REQUIRED"
    read = run(root, "query", "check", "--path", path, "--finalize-ready")
    assert json.loads(read.stdout)["error"]["code"] == "AIWF-RECOVERY-REQUIRED"
    assert _snapshot_tree(root) == before


def test_ambiguous_shared_storage_refuses_writes(project):
    root = project
    nested = root / "another"
    (nested / ".aiwf/records").mkdir(parents=True)
    (nested / ".aiwf/config.yaml").write_text("aiwf_layout_version: 2\n")
    (root / ".aiwf/config.yaml").write_text("aiwf_layout_version: 2\nrecord_root: another/.aiwf/records\n")
    before = _snapshot_tree(root)
    rejected = run(root, "mutate", "new-task", "wrong")
    assert rejected.returncode == 2 and json.loads(rejected.stdout)["diagnostics"][0]["code"] == "AIWF-LOCK-UNSUPPORTED"
    assert before == _snapshot_tree(root)


def test_legacy_root_override_cannot_lease_an_enclosing_projects_records(project):
    outer = project
    inner = outer / "inner"
    inner.mkdir()
    (outer / ".aiwf/config.yaml").write_text("aiwf_layout_version: 2\nrecord_root: inner/docs\n")
    task = create(outer)
    # A legacy CLI can supply a repo root that contains no runtime or config.
    # Both roots would otherwise allocate under the same inner/docs directory.
    before = _snapshot_tree(outer)
    result = subprocess.run([sys.executable, "-B", str(outer / ".aiwf/bin/ai_workflow.py"),
                             "--repo-root", str(inner), "new-task", "duplicate_lease"],
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 2 and "AIWF-LOCK-UNSUPPORTED" in result.stderr
    assert _snapshot_tree(outer) == before
    assert run(outer, "query", "inspect", "--path", task).returncode == 0


def test_nested_installed_projects_require_disjoint_storage_even_with_explicit_target(project):
    outer = project
    inner = outer / "inner"
    shutil.copytree(outer / ".aiwf", inner / ".aiwf")
    outer_task = create(outer, "outer")
    inner_task = create(inner, "inner")
    relative_inner = (inner / inner_task).relative_to(outer).as_posix()
    # Check an explicit legacy override while both project configs are disjoint.
    before = _snapshot_tree(outer)
    result = run(outer, "record", "--path", relative_inner, "--kind", "fix", "--summary", "cross_owner")
    assert result.returncode == 2 and "AIWF-LOCK-UNSUPPORTED" in result.stderr
    assert _snapshot_tree(outer) == before
    # Shared global events are also a conflicting layout even with disjoint task roots.
    (outer / ".aiwf/config.yaml").write_text("aiwf_layout_version: 2\nevent_log: inner/.aiwf/events/events.jsonl\n")
    before = _snapshot_tree(outer)
    for prefix in ([], ["mutate"]):
        result = run(outer, *prefix, "record", "--path", outer_task, "--kind", "fix", "--summary", "overlap")
        assert result.returncode == 2 and "AIWF-LOCK-UNSUPPORTED" in result.stderr + result.stdout
    assert _snapshot_tree(outer) == before
    assert run(inner, "mutate", "record", "--path", inner_task, "--kind", "fix", "--summary", "inner").returncode == 0


@pytest.mark.parametrize("fault", ["diagnostic_error", "read_error"])
def test_finalize_post_write_diagnostic_failure_preserves_manifest_and_requires_reconciliation(project, fault):
    root = project
    path = create(root)
    _prepare_finalize_ready_task(root, root / path)
    child = IMPORT + """
os.environ['AIWF_EVENT_LOG'] = '1'
original = runtime._collect_task_diagnostics
def fail_refresh(root, target, **kw):
    if kw['include_finalize_checks']:
        return original(root, target, **kw)
    if sys.argv[1] == 'read_error':
        raise OSError('synthetic post-write read error')
    return [runtime.Diagnostic('error', 'TEST-POSTWRITE', target.name,
                               'synthetic post-write finding', '', False)]
runtime._collect_task_diagnostics = fail_refresh
sys.exit(runtime.main(['--repo-root', str(Path.cwd()), 'mutate', 'finalize', '--path', sys.argv[2]]))
"""
    response = run(root, fault, path, source=child)
    receipt = json.loads(response.stdout)
    assert response.returncode == 2 and receipt["operation_status"] == "failed"
    expected_state = "unknown" if fault == "read_error" else "partially_applied"
    assert receipt["mutation_state"] == expected_state and receipt["requires_reconciliation"]
    assert receipt["target"] == path
    assert 'workflow_phase: "finalized"' in (root / path / "task.md").read_text()
    assert "status: Done" in (root / path).parent.joinpath("index.md").read_text()
    for log in (root / path / ".aiwf/events.jsonl", root / ".aiwf/events/events.jsonl"):
        events = [json.loads(line) for line in log.read_text().splitlines()]
        closure, = [e for e in events if e.get("event_type") == "finalize_success"]
        assert closure["artifact_manifest"]
        audits = [e for e in events if e.get("command") == "finalize"]
        if fault == "diagnostic_error":
            audit, = audits
            assert audit["result"] == {"exit_code": 2, "status": "error"}
            assert "TEST-POSTWRITE" in audit["diagnostics"]["codes"]
        else:
            assert not audits
    assert json.loads((root / ".aiwf-mutation-pending").read_text())["target"] == path
    before = _snapshot_tree(root)
    subsequent = run(root, "mutate", "finalize", "--path", path)
    assert json.loads(subsequent.stdout)["diagnostics"][0]["code"] == "AIWF-RECOVERY-REQUIRED"
    assert _snapshot_tree(root) == before


def test_hardlinked_index_and_symlinked_profile_are_rejected_before_evidence_writes(project, tmp_path):
    root = project
    path = create(root)
    index = (root / path).parent / "index.md"
    os.link(index, tmp_path / "other-index")
    before = _snapshot_tree(root)
    rejected = run(root, "mutate", "new-task", "later")
    assert json.loads(rejected.stdout)["diagnostics"][0]["code"] == "AIWF-LOCK-UNSUPPORTED"
    assert _snapshot_tree(root) == before
    (tmp_path / "other-index").unlink()
    (root / ".aiwf/metadata.current").symlink_to(tmp_path / "other-profile")
    before = _snapshot_tree(root)
    rejected = run(root, "mutate", "record", "--path", path, "--kind", "fix", "--summary", "text")
    assert json.loads(rejected.stdout)["diagnostics"][0]["code"] == "AIWF-LOCK-UNSUPPORTED"
    assert _snapshot_tree(root) == before


def test_reentrant_writer_permits_nested_reads_but_read_promotion_is_rejected(project):
    observed = run(project, source=IMPORT + """
root = Path.cwd()
with locks.workflow_lock(root, writer=True, operation='outer'):
    with locks.workflow_lock(root, writer=True, operation='nested-write'):
        with locks.workflow_lock(root, writer=False, operation='nested-read'):
            assert not locks.mutation_started()
with locks.workflow_lock(root, writer=False, operation='outer-read'):
    try:
        with locks.workflow_lock(root, writer=True, operation='upgrade'):
            raise AssertionError('unexpected promotion')
    except locks.WorkflowLockError as error:
        assert error.code == 'AIWF-LOCK-UNSUPPORTED'
""")
    assert observed.returncode == 0, observed.stderr


def test_unknown_platform_allows_only_legacy_observation_without_pending_recovery(project):
    task = create(project)
    simulation = IMPORT + """
import guidance
locks.sys.platform = 'unknown_platform'
entrypoint = guidance if sys.argv[1] == 'guidance' else runtime
sys.exit(entrypoint.main(['--repo-root', str(Path.cwd()), *sys.argv[2:]]))
"""
    before = _snapshot_tree(project)
    for args in (["core", "inspect", "--path", task], ["core", "guard", "--pre-edit", "--path", task],
                 ["guidance", "show", "--scope", "validation"]):
        observed = run(project, *args, source=simulation)
        assert observed.returncode == 0 and observed.stdout, (args, observed.stderr)
        assert "Unconfirmed observation" in observed.stderr
    for args in (["core", "mutate", "new-task", "wrong"], ["core", "query", "inspect", "--path", task],
                 ["core", "check", "--finalize-ready", "--path", task], ["core", "finalize", "--dry-run", "--path", task],
                 ["guidance", "show", "--format", "json", "--scope", "validation"]):
        refused = run(project, *args, source=simulation)
        assert refused.returncode == 2 and "AIWF-LOCK-UNSUPPORTED" in refused.stdout + refused.stderr
        assert "Unconfirmed observation" not in refused.stderr
    assert _snapshot_tree(project) == before
    (project / ".aiwf-mutation-pending").write_text("{}\n")
    refused = run(project, "core", "inspect", "--path", task, source=simulation)
    assert refused.returncode == 2 and "AIWF-RECOVERY-REQUIRED" in refused.stderr
    assert not refused.stdout


def mountinfo_row(mountpoint, *, fsroot="/project", kind="ext4", mount_id=41, parent=1):
    target = str(mountpoint).replace("\\", r"\134").replace(" ", r"\040")
    return f"{mount_id} {parent} 8:1 {fsroot} {target} rw,relatime - {kind} /dev/fixture rw\n"


def run_with_mountinfo(project, mountinfo, *args, guidance=False, fdinfo="mnt_id:\t41\n"):
    # Simulate the kernel's mount metadata. Exercise the installed Runtime and its
    # real config reader, path checks, lease, marker and output contracts.
    simulation = IMPORT + """
import guidance
import io
import json
from unittest.mock import patch

mountinfo, fdinfo = json.loads(sys.argv[1])
original = Path.open
def open_proc(path, mode='r', *args, **kw):
    if path == Path('/proc/self/mountinfo'):
        content = mountinfo
    elif path.parent == Path('/proc/self/fdinfo'):
        content = fdinfo
    else:
        return original(path, mode, *args, **kw)
    if content is None:
        raise FileNotFoundError(path)
    raw = io.BytesIO(os.fsencode(content))
    return raw if 'b' in mode else io.TextIOWrapper(raw, **kw)

entry = guidance if sys.argv[2] == 'guidance' else runtime
with patch.object(sys, 'platform', 'linux'), patch.object(Path, 'open', open_proc):
    sys.exit(entry.main(['--repo-root', str(Path.cwd()), *sys.argv[3:]]))
"""
    return run(project, json.dumps([mountinfo, fdinfo]), "guidance" if guidance else "core", *args, source=simulation)


def assert_unsupported(response, reason):
    assert response.returncode == 2, response.stdout + response.stderr
    receipt = json.loads(response.stdout)
    assert receipt["operation_status"] == "unsupported"
    assert receipt["mutation_state"] == "not_applied"
    diagnostic, = receipt["diagnostics"]
    assert diagnostic["code"] == "AIWF-LOCK-UNSUPPORTED"
    assert reason in diagnostic["message"]


@pytest.mark.parametrize("kind,fsroot,reason", [
    ("ext2", "/", None), ("ext3", "/", None), ("ext4", "/", None),
    ("xfs", "/", None), ("btrfs", "/", None), ("tmpfs", "/", None), ("overlay", "/", None),
    ("ext4", "/workspace", None), ("xfs", "/project", "unqualified_mount"),
    ("btrfs", "/@subvolume", "unqualified_mount"), ("overlay", "/project", "unqualified_mount"),
    ("nfs", "/", "unsupported_filesystem"), ("cifs", "/", "unsupported_filesystem"),
    ("unknownfs", "/", "unsupported_filesystem"), ("9p", "/", "unsupported_filesystem"),
])
def test_linux_filesystem_and_subdirectory_policy(project, kind, fsroot, reason):
    table = mountinfo_row(project, fsroot=fsroot, kind=kind)
    before = _snapshot_tree(project)
    response = run_with_mountinfo(project, table, "mutate", "new-task", "qualified")
    if reason is None:
        assert response.returncode == 0, response.stdout + response.stderr
        assert (project / json.loads(response.stdout)["target"] / "task.md").is_file()
    else:
        assert_unsupported(response, reason)
        assert _snapshot_tree(project) == before


@pytest.mark.parametrize("fsroot", ["/", "/workspace"])
def test_linux_docker_nsfs_entry_coexists_with_qualified_ext4(project, fsroot):
    # Docker's nsfs root is a kernel namespace name. This entry was observed
    # alongside the ext4 filesystem during the native host/container test.
    table = (mountinfo_row(project, fsroot=fsroot) +
             "318 30 0:4 net:[4026532235] /run/docker/netns/16642b3440d7 rw shared:296 - nsfs nsfs rw\n")
    response = run_with_mountinfo(project, table, "mutate", "new-task", "owned")
    assert response.returncode == 0, response.stdout + response.stderr
    assert (project / json.loads(response.stdout)["target"] / "task.md").is_file()


@pytest.mark.parametrize("table", [
    None, "", "20 1 8:1 / / rw", "20 1 - ext4 /dev/fixture rw",
    "20 1 8:1 / / rw - ", "20 1 8:1 / /unrelated rw - ext4 /dev/fixture rw",
    "41 1 8:1 relative / rw - ext4 /dev/fixture rw",
])
def test_unreadable_or_incomplete_mountinfo_rejects_without_mutation(project, table):
    before = _snapshot_tree(project)
    assert_unsupported(run_with_mountinfo(project, table, "mutate", "new-task", "uncertain"), "unqualified_mount")
    observed = run_with_mountinfo(project, table, "list")
    assert observed.returncode == 2 and "unqualified_mount" in observed.stderr
    assert _snapshot_tree(project) == before


@pytest.mark.parametrize("fdinfo", [None, "", "mnt_id:\tunknown\n", "mnt_id:\t99\n"])
def test_unresolved_effective_mount_refuses_qualification(project, fdinfo):
    table = mountinfo_row(project) + mountinfo_row(project, kind="xfs", mount_id=42, parent=41)
    before = _snapshot_tree(project)
    response = run_with_mountinfo(project, table, "mutate", "new-task", "ambiguous", fdinfo=fdinfo)
    assert_unsupported(response, "unqualified_mount")
    assert _snapshot_tree(project) == before


def test_stacked_mount_uses_the_visible_filesystem(project):
    table = mountinfo_row(project) + mountinfo_row(project, kind="xfs", mount_id=42, parent=41)
    before = _snapshot_tree(project)
    response = run_with_mountinfo(project, table, "mutate", "new-task", "stacked", fdinfo="mnt_id:\t42\n")
    assert_unsupported(response, "unqualified_mount")
    assert _snapshot_tree(project) == before


def test_mount_hidden_under_a_covered_root_does_not_own_visible_records(project):
    records = project / ".aiwf/records"
    records.mkdir()
    table = (mountinfo_row(project, mount_id=40) +
             mountinfo_row(records, fsroot="/covered", mount_id=42, parent=40) +
             mountinfo_row(project, mount_id=41, parent=40))
    response = run_with_mountinfo(project, table, "mutate", "new-task", "visible_root")
    assert response.returncode == 0, response.stdout + response.stderr
    assert (project / json.loads(response.stdout)["target"] / "task.md").is_file()


def test_unresolved_descendant_mount_parent_fails_closed(project):
    table = mountinfo_row(project) + mountinfo_row(project / ".aiwf/records", mount_id=42, parent=99)
    before = _snapshot_tree(project)
    response = run_with_mountinfo(project, table, "mutate", "new-task", "unknown_parent")
    assert_unsupported(response, "unqualified_mount")
    assert _snapshot_tree(project) == before


def test_known_unsupported_filesystem_still_allows_legacy_observation(project):
    table = mountinfo_row(project, fsroot="/", kind="nfs")
    before = _snapshot_tree(project)
    response = run_with_mountinfo(project, table, "next-id")
    assert response.returncode == 0 and "Unconfirmed observation" in response.stderr
    assert _snapshot_tree(project) == before


def test_marker_creation_permission_error_is_actionable_and_precedes_writes(project):
    simulation = IMPORT + """
import errno
from unittest.mock import patch

original = os.open
def deny_marker(path, flags, *args, **kw):
    if path == locks.MARKER and flags & os.O_CREAT:
        raise PermissionError(errno.EACCES, 'marker creation denied')
    return original(path, flags, *args, **kw)

with patch.object(os, 'open', deny_marker):
    sys.exit(runtime.main(['--repo-root', str(Path.cwd()), 'mutate', 'new-task', 'denied']))
"""
    before = _snapshot_tree(project)
    assert_unsupported(run(project, source=simulation), "marker_permission_denied")
    assert _snapshot_tree(project) == before


@pytest.mark.parametrize("config", [
    None, "", "unrelated: setting\n", "not a layout\n", "aiwf_layout_version: invalid\n",
    "aiwf_layout_version: -1\n", "aiwf_layout_version: 42\n",
    "aiwf_layout_version: 2\nrecord_root: ledger\nrecord_root: archive\n",
    "aiwf_layout_version: 2\nevent_log: ../shared/events.jsonl\n",
    "aiwf_layout_version: 2\nrecord_root: /external/records\n",
])
def test_ext4_subdirectory_requires_a_valid_owner_config(project, config):
    path = project / ".aiwf/config.yaml"
    if config is None:
        path.unlink()  # The Runtime alone still identifies a legacy workflow root.
    else:
        path.write_text(config)
    before = _snapshot_tree(project)
    result = run_with_mountinfo(project, mountinfo_row(project), "mutate", "new-task", "unowned")
    assert result.returncode == 2 and "AIWF-LOCK-UNSUPPORTED" in result.stdout
    assert _snapshot_tree(project) == before


@pytest.mark.parametrize("kind", ["hardlink", "symlink"])
def test_ext4_subdirectory_rejects_shared_config_before_writing(project, tmp_path, kind):
    config = project / ".aiwf/config.yaml"
    outside = tmp_path / "shared.yaml"
    config.rename(outside)
    if kind == "hardlink":
        os.link(outside, config)
    else:
        config.symlink_to(outside)
    before = _snapshot_tree(project)
    response = run_with_mountinfo(project, mountinfo_row(project), "mutate", "new-task", "shared_config")
    assert_unsupported(response, "unsafe_storage_path")
    assert _snapshot_tree(project) == before


def test_ext4_subdirectory_reports_a_symlinked_events_directory(project, tmp_path):
    outside = tmp_path / "other-events"
    outside.mkdir()
    (project / ".aiwf/events").symlink_to(outside, target_is_directory=True)
    before = _snapshot_tree(project)
    response = run_with_mountinfo(project, mountinfo_row(project), "mutate", "new-task", "foreign_events")
    assert_unsupported(response, "unsafe_storage_path")
    assert _snapshot_tree(project) == before and not list(outside.iterdir())


@pytest.mark.parametrize("config", [
    "layout:\n  records_root: custom/tasks\n",
    "aiwf_layout_version: 2\nrecord_root: custom/tasks\nevent_log: journal/data.jsonl\n",
], ids=["v1", "v2"])
def test_initialized_custom_layout_works_inside_an_ext4_workspace(project, config):
    # The full repository may itself be a child of the bind-mounted workspace.
    (project / ".aiwf/config.yaml").write_text(config)
    table = mountinfo_row(project.parent)
    response = run_with_mountinfo(project, table, "mutate", "new-task", "owned")
    assert response.returncode == 0, response.stdout + response.stderr
    task = Path(json.loads(response.stdout)["target"])
    assert task.parent.parent == Path("custom/tasks")
    assert (project / task / "task.md").is_file()


@pytest.mark.parametrize("explicit", [False, True], ids=["default_docs", "explicit_docs"])
def test_records_commands_and_backfill_on_a_separate_docs_mount(project, explicit):
    config = "aiwf_layout_version: 2\n" + ("docs_root: .aiwf/docs\n" if explicit else "")
    (project / ".aiwf/config.yaml").write_text(config)
    docs = project / ".aiwf/docs"
    docs.mkdir()
    table = mountinfo_row(project) + mountinfo_row(docs, mount_id=42, parent=41)
    for args in (["next-id"], ["query", "context", "--full-workflow"], ["mutate", "new-task", "one"]):
        response = run_with_mountinfo(project, table, *args)
        assert response.returncode == 0, response.stdout + response.stderr
    response = run_with_mountinfo(project, table, "show", "--scope", "fixture", "--format", "json", guidance=True)
    assert response.returncode == 0, response.stdout + response.stderr

    # A repository-wide check inspects docs/knowledge, unlike a records-only command.
    check = run_with_mountinfo(project, table, "check")
    assert check.returncode == 2 and "nested_storage_mount" in check.stderr
    source = ".aiwf/records/ai_20260501/001_legacy"
    (project / source).mkdir(parents=True)
    before = _snapshot_tree(project)
    args = ["backfill", source, "--date", "20260501"]
    rejected = run_with_mountinfo(project, table, *args)
    assert rejected.returncode == 2 and "nested_storage_mount" in rejected.stderr
    assert _snapshot_tree(project) == before
    accepted = run_with_mountinfo(project, table, *args, "--no-knowledge-decision")
    assert accepted.returncode == 0, accepted.stdout + accepted.stderr
    assert (project / source / "backfill_source.json").is_file() and not list(docs.iterdir())
    complete = _snapshot_tree(project)
    noop = run_with_mountinfo(project, table, *args)
    assert noop.returncode == 0 and "AIWF-BACKFILL-NOOP" in noop.stdout
    assert _snapshot_tree(project) == complete


@pytest.mark.parametrize("child", ["knowledge", "knowledge/decisions", "examples"])
def test_repo_check_qualifies_only_the_knowledge_paths_it_reads_on_a_bind(project, child):
    mounted = project / ".aiwf/docs" / child
    mounted.mkdir(parents=True)
    docs_mount = mountinfo_row(mounted, mount_id=42, parent=41)
    before = _snapshot_tree(project)
    bound = run_with_mountinfo(project, mountinfo_row(project) + docs_mount, "check")
    if child.startswith("knowledge"):
        assert bound.returncode == 2 and "nested_storage_mount" in bound.stderr
    else:
        assert bound.returncode == 0, bound.stdout + bound.stderr
    ordinary = run_with_mountinfo(project, mountinfo_row(project, fsroot="/") + docs_mount, "check")
    assert ordinary.returncode == 0, ordinary.stdout + ordinary.stderr
    assert _snapshot_tree(project) == before


@contextmanager
def without_search_permission(directory):
    old_mode = directory.stat().st_mode & 0o7777
    directory.chmod(0)
    try:
        if os.access(directory, os.X_OK):
            pytest.skip("requires an account subject to POSIX directory search permissions")
        yield
    finally:
        directory.chmod(old_mode)


def assert_search_permission_diagnostic(response, project, relative):
    diagnostic = response.stdout + response.stderr
    assert response.returncode == 2, diagnostic
    assert "search" in diagnostic.lower() and relative in diagnostic, diagnostic
    assert str(project) not in diagnostic and "Traceback" not in diagnostic, diagnostic


def test_backfill_search_permission_refuses_before_writes(project):
    source = ".aiwf/records/ai_20260501/001_legacy"
    (project / source).mkdir(parents=True)
    knowledge = project / ".aiwf/docs/knowledge"
    knowledge.mkdir(parents=True)
    args = ["backfill", source, "--date", "20260501"]
    before = _snapshot_tree(project)
    with without_search_permission(knowledge):
        refused = run(project, *args)
    assert_search_permission_diagnostic(refused, project, ".aiwf/docs/knowledge")
    assert _snapshot_tree(project) == before


def test_backfill_search_permission_optional_path_and_idempotence(project):
    source = ".aiwf/records/ai_20260501/001_legacy"
    (project / source).mkdir(parents=True)
    knowledge = project / ".aiwf/docs/knowledge"
    knowledge.mkdir(parents=True)
    args = ["backfill", source, "--date", "20260501"]
    with without_search_permission(knowledge):
        accepted = run(project, *args, "--no-knowledge-decision")
    assert accepted.returncode == 0, accepted.stdout + accepted.stderr
    assert (project / source / "backfill_source.json").is_file() and not list(knowledge.iterdir())
    complete = _snapshot_tree(project)
    with without_search_permission(knowledge):
        noop = run(project, *args)
    assert noop.returncode == 0 and "AIWF-BACKFILL-NOOP" in noop.stdout
    assert _snapshot_tree(project) == complete


@pytest.mark.parametrize("fsroot", ["/", "/workspace"])
def test_repo_check_reports_denied_search_permission_instead_of_missing(project, fsroot):
    knowledge = project / ".aiwf/docs/knowledge"
    for name in ("patterns", "bugs", "decisions"):
        (knowledge / name).mkdir(parents=True)
    before = _snapshot_tree(project)
    with without_search_permission(knowledge):
        response = run_with_mountinfo(project, mountinfo_row(project, fsroot=fsroot), "check")
    assert_search_permission_diagnostic(response, project, ".aiwf/docs/knowledge")
    assert "knowledge category missing" not in response.stdout
    assert _snapshot_tree(project) == before


@pytest.mark.parametrize("args", [("query", "context"), ("mutate", "new-task", "denied")])
@pytest.mark.parametrize("denied", ["owner_marker", "records_ancestor"])
def test_structured_search_permission_cannot_establish_records_owner(project, args, denied):
    records = project / ".aiwf/records"
    if denied == "owner_marker":
        # Ordinary task paths remain accessible, but the nested owner cannot be inspected.
        blocked = records / ".aiwf"
    else:
        blocked = records
        (project / ".aiwf/config.yaml").write_text("aiwf_layout_version: 2\nrecord_root: .aiwf/records/tasks\n")
    blocked.mkdir(parents=True)
    before = _snapshot_tree(project)
    with without_search_permission(blocked):
        response = run(project, *args)
    assert_search_permission_diagnostic(response, project, ".aiwf/records")
    receipt = json.loads(response.stdout)
    if args[0] == "mutate":
        assert_unsupported(response, "search")
        assert not receipt["requires_reconciliation"]
    else:
        assert receipt["error"]["code"] == "AIWF-LOCK-UNSUPPORTED" and receipt["result"] is None
    assert _snapshot_tree(project) == before


def test_search_permission_after_marker_requires_reconciliation(project):
    # The injected failure occurs after the real native writer has recorded its intent.
    source = IMPORT + """
original = locks.mark_mutation_started
def denied_after_start(path=None):
    original(path)
    locks.verify_path(Path.cwd(), Path.cwd() / 'private/child')
locks.mark_mutation_started = denied_after_start
sys.exit(runtime.main(['--repo-root', str(Path.cwd()), 'mutate', 'new-task', 'partial']))
"""
    blocked = project / "private"
    blocked.mkdir()
    with without_search_permission(blocked):
        response = run(project, source=source)
    assert response.returncode == 2, response.stdout + response.stderr
    receipt = json.loads(response.stdout)
    assert receipt["mutation_state"] == "unknown" and receipt["requires_reconciliation"]
    assert receipt["diagnostics"][0]["code"] == "AIWF-MUTATION-INCOMPLETE"
    assert (project / ".aiwf-mutation-pending").is_file()
    assert str(project) not in response.stdout and "Traceback" not in response.stderr


def test_backfill_rejects_a_regular_file_in_the_decision_parent_path(project):
    docs = project / ".aiwf/docs"
    docs.mkdir()
    (docs / "knowledge").write_text("existing project file\n")
    source = ".aiwf/records/ai_20260501/001_legacy"
    (project / source).mkdir(parents=True)
    before = _snapshot_tree(project)
    response = run_with_mountinfo(project, mountinfo_row(project), "backfill", source, "--date", "20260501")
    assert response.returncode == 2 and "unsafe_storage_path" in response.stderr
    assert "Traceback" not in response.stderr and _snapshot_tree(project) == before


def test_v1_docs_mount_is_checked_when_it_contains_the_records(project):
    (project / ".aiwf/config.yaml").write_text("layout:\n  records_root: docs\n")
    docs = project / "docs"
    docs.mkdir()
    table = mountinfo_row(project) + mountinfo_row(docs, mount_id=42, parent=41)
    before = _snapshot_tree(project)
    response = run_with_mountinfo(project, table, "mutate", "new-task", "shared")
    assert_unsupported(response, "nested_storage_mount")
    assert _snapshot_tree(project) == before


def test_qualified_ext4_bind_allows_native_writer_and_structured_readers(project):
    table = mountinfo_row(project)
    created = run_with_mountinfo(project, table, "new-task", "native")
    assert created.returncode == 0, created.stderr
    before = _snapshot_tree(project)
    listed = run_with_mountinfo(project, table, "query", "list")
    assert listed.returncode == 0, listed.stdout + listed.stderr
    task, = json.loads(listed.stdout)["result"]["tasks"]
    assert task["task_name"] == "native"
    response = run_with_mountinfo(project, table, "show", "--scope", "fixture", "--format", "json", guidance=True)
    assert response.returncode == 0, response.stdout + response.stderr
    assert json.loads(response.stdout)["result"] == {"selector": {"scope": "fixture"}, "notes": []}
    assert _snapshot_tree(project) == before


def test_local_subdirectory_mount_checks_configured_storage_for_all_entrypoints(project):
    (project / ".aiwf/config.yaml").write_text(
        'aiwf_layout_version: 2\nrecord_root: ledger\nevent_log: public/events.jsonl\n'
    )
    # A same-device mount below a custom records root is invisible to st_dev
    # checks and is outside the task that the writer would create.
    child_mount = project / "ledger/previous/tasks"
    child_mount.mkdir(parents=True)
    table = mountinfo_row(project) + mountinfo_row(child_mount, fsroot="/shared", mount_id=42, parent=41)
    before = _snapshot_tree(project)
    for args in (["new-task", "wrong"], ["mutate", "new-task", "wrong"], ["list"], ["query", "list"]):
        response = run_with_mountinfo(project, table, *args)
        assert response.returncode == 2, response.stdout + response.stderr
        assert "nested_storage_mount" in response.stdout + response.stderr
    for args in (["show", "--scope", "fixture"], ["show", "--scope", "fixture", "--format", "json"]):
        response = run_with_mountinfo(project, table, *args, guidance=True)
        assert response.returncode == 2 and "nested_storage_mount" in response.stdout + response.stderr
    assert _snapshot_tree(project) == before


@pytest.mark.parametrize("name", ["team\rreturn", "team\u00a0space", "team\u2028separator"])
def test_mountinfo_preserves_literal_whitespace_in_workspace_paths(project, name):
    root = project.rename(project.with_name(name))
    records = root / ".aiwf/records"
    records.mkdir()
    table = mountinfo_row(root.parent) + mountinfo_row(records, fsroot="/shared", mount_id=42, parent=41)
    before = _snapshot_tree(root)
    response = run_with_mountinfo(root, table, "mutate", "new-task", "foreign")
    assert_unsupported(response, "nested_storage_mount")
    assert _snapshot_tree(root) == before


@pytest.mark.parametrize("fsroot", ["/", "/workspace"])
def test_unrelated_mount_with_space_in_super_options_allows_ext4_writer(project, fsroot):
    table = (mountinfo_row(project, fsroot=fsroot) +
             "42 1 0:42 / /shared rw - 9p host rw,aname=Team Archive,access=client\n")
    response = run_with_mountinfo(project, table, "mutate", "new-task", "owned")
    assert response.returncode == 0, response.stdout + response.stderr
    assert (project / json.loads(response.stdout)["target"] / "task.md").is_file()


def test_mount_with_space_in_super_options_still_covers_workflow_storage(project):
    records = project / ".aiwf/records"
    records.mkdir()
    row = mountinfo_row(records, fsroot="/", kind="9p", mount_id=42, parent=41)
    table = mountinfo_row(project) + row.removesuffix("rw\n") + "rw,aname=Team Archive,access=client\n"
    before = _snapshot_tree(project)
    response = run_with_mountinfo(project, table, "mutate", "new-task", "blocked")
    assert_unsupported(response, "nested_storage_mount")
    assert _snapshot_tree(project) == before


@pytest.mark.parametrize("post", ["", "9p", "9p host", " host rw", "9p  rw", "9p host ", "9p host  "])
def test_malformed_unrelated_mount_is_rejected_before_write(project, post):
    table = mountinfo_row(project) + f"42 1 0:42 / /shared rw - {post}\n"
    before = _snapshot_tree(project)
    response = run_with_mountinfo(project, table, "mutate", "new-task", "blocked")
    assert_unsupported(response, "unqualified_mount")
    assert _snapshot_tree(project) == before
