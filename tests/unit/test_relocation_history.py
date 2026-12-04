import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from test_ai_workflow import REPO_ROOT, _copy_supported_install_set, _seed_current_v2_repo, _snapshot_tree, ai_workflow


def native(root, *args):
    result = subprocess.run(
        [sys.executable, "-B", str(root / ".aiwf/bin/ai_workflow.py"), "--repo-root", str(root), *args],
        cwd=root, capture_output=True, text=True, timeout=30,
        env={**os.environ, "AIWF_EVENT_LOG": "0"},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def task_paths(root):
    tasks = json.loads(native(root, "query", "list"))["result"]["tasks"]
    return {task["task_name"]: root / task["task_path"] for task in tasks}


def maintenance(root, command, mode, source=REPO_ROOT):
    flags = ["--legacy-docs"] if command == "relocate" else ["--migrate-legacy-docs", "--source", str(source)]
    return ai_workflow.main(["--repo-root", str(root), command, mode, *flags])


@pytest.mark.parametrize("command,mode", [
    ("relocate", "--dry-run"), ("relocate", "--apply"),
    ("upgrade", "--check"), ("upgrade", "--dry-run"), ("upgrade", "--apply"),
])
@pytest.mark.parametrize("moved", ["records", "event"])
def test_relocation_preserves_existing_configured_history(tmp_path, capsys, command, mode, moved):
    root = _seed_current_v2_repo(tmp_path)
    records = "docs/knowledge/records" if moved == "records" else ".aiwf/records"
    event = "docs/knowledge/events.jsonl" if moved == "event" else ".aiwf/events/events.jsonl"
    (root / ".aiwf/config.yaml").write_text(
        f"aiwf_layout_version: 2\ndocs_root: .aiwf/historical-docs\nrecord_root: {records}\nevent_log: {event}\n"
    )
    (root / records).mkdir(parents=True, exist_ok=True)
    (root / event).parent.mkdir(parents=True, exist_ok=True)
    (root / event).write_bytes(b'{"event_type":"original"}\n')
    native(root, "new-task", "existing_project", "--date", "20260610", "--allow-non-today-date")
    assert task_paths(root)["existing_project"].parent.parent == root / records
    before = _snapshot_tree(root)

    rc = maintenance(root, command, mode)
    output = capsys.readouterr()
    assert rc == 2, output.out + output.err
    assert (records if moved == "records" else event) in output.out + output.err
    assert _snapshot_tree(root) == before


@pytest.mark.parametrize("command", ["relocate", "upgrade"])
@pytest.mark.parametrize("layout,records,final_records", [
    (1, "docs", ".aiwf/records"),
    (1, ".aiwf/historical-records", ".aiwf/historical-records"),
    (2, "docs/knowledge/records", "docs/knowledge/records"),
    (2, ".aiwf/historical-records", ".aiwf/historical-records"),
])
def test_successful_migration_keeps_prior_task_readable(tmp_path, command, layout, records, final_records):
    root = _seed_current_v2_repo(tmp_path)
    config = root / ".aiwf/config.yaml"
    if layout == 1:
        config.write_text(f"layout:\n  records_root: {records}\n")
    else:
        config.write_text(f"aiwf_layout_version: 2\ndocs_root: .aiwf/historical-docs\nrecord_root: {records}\n")
    (root / records).mkdir(parents=True, exist_ok=True)
    legacy = root / "docs/diagnostics.md"
    legacy.write_text("move this document")
    if layout == 1:
        # The canonical installed guide would otherwise conflict with this legacy guide.
        (root / ".aiwf/docs/diagnostics.md").unlink(missing_ok=True)
    day_task = Path("ai_20260610/001_existing_project")
    if records == "docs":
        historical = root / records / day_task
        historical.mkdir(parents=True)
        (historical / "task.md").write_text("historical task\n")
    else:
        native(root, "new-task", "existing_project", "--date", "20260610", "--allow-non-today-date")
    history = (task_paths(root)["existing_project"] / "task.md").read_bytes()
    event = root / ".aiwf/events/events.jsonl"
    event.parent.mkdir(parents=True, exist_ok=True)
    event.write_bytes(b'{"event_type":"prior"}\n')

    if records.startswith("docs/knowledge"):
        # The configured knowledge tree stays in place when legacy migration is disabled.
        flags = [] if command == "relocate" else ["--source", str(REPO_ROOT)]
        rc = ai_workflow.main(["--repo-root", str(root), command, "--apply", *flags])
    else:
        rc = maintenance(root, command, "--apply")
    assert rc == 0
    assert task_paths(root)["existing_project"] == root / final_records / day_task
    assert (root / final_records / day_task / "task.md").read_bytes() == history
    assert event.read_bytes() == b'{"event_type":"prior"}\n'
    native(root, "query", "context")
    native(root, "new-task", "after_change", "--date", "20260611", "--allow-non-today-date")


@pytest.mark.parametrize("mode", ["--check", "--dry-run", "--apply"])
@pytest.mark.parametrize("case", ["task", "task_alias", "unrelated_uppercase_day"])
def test_upgrade_member_cannot_replace_existing_task_evidence(tmp_path, capsys, mode, case):
    root = tmp_path / "target"
    root.mkdir()
    _seed_current_v2_repo(root)
    records = ".aiwf/docs/project-records"
    (root / ".aiwf/config.yaml").write_text(f"aiwf_layout_version: 2\nrecord_root: {records}\n")
    (root / records).mkdir(parents=True)
    native(root, "new-task", "existing_project", "--date", "20260610", "--allow-non-today-date")
    task = task_paths(root)["existing_project"]
    task_bytes = (task / "task.md").read_bytes()
    source = tmp_path / "package"
    _copy_supported_install_set(REPO_ROOT, source)
    if case == "task":
        relative = task.relative_to(root) / "task.md"
    elif case == "task_alias":
        relative = Path(records, task.parent.name.upper(), task.name, "task.md")
    else:
        relative = Path(records, "AI_20260611", "notes.md")
        (root / relative.parent).mkdir(parents=True)
        (root / relative).write_text("project document\n")
    rejected = case != "unrelated_uppercase_day" and (root / relative).exists()
    member = source / relative
    member.parent.mkdir(parents=True)
    member.write_text("packaged documentation\n")
    before = _snapshot_tree(root)

    rc = maintenance(root, "upgrade", mode, source)
    output = capsys.readouterr()
    assert rc == (2 if rejected else 0), output.out + output.err
    if rejected:
        assert str(relative) in output.out + output.err
    if rejected or mode != "--apply":
        assert _snapshot_tree(root) == before
    else:
        assert (root / relative).read_bytes() == member.read_bytes()
        assert (task_paths(root)["existing_project"] / "task.md").read_bytes() == task_bytes
