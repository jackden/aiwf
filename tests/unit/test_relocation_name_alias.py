import os
import shutil
import subprocess
import sys

import pytest

from test_ai_workflow import REPO_ROOT, _copy_supported_install_set, _init_repo, _snapshot_tree, ai_workflow


@pytest.mark.parametrize("case", ["moved_file_parent", "healthy_alias", "installed_file", "installed_event", "normalized"])
@pytest.mark.parametrize("mode", ["--dry-run", "--apply"])
def test_missing_destinations_use_native_directory_name_semantics(tmp_path, capsys, case, mode):
    root = tmp_path / "target"
    root.mkdir()
    _init_repo(root)
    package = REPO_ROOT
    shutil.copytree(REPO_ROOT / ".aiwf/bin", root / ".aiwf/bin",
                    ignore=shutil.ignore_patterns("__pycache__"))
    source = root / "docs/knowledge"
    source.mkdir(parents=True)
    if case == "healthy_alias":
        (source / "history").mkdir()
        (source / "history/archive.md").write_text("legacy archive\n")
    else:
        (source / "history").write_text("a legacy file\n")
    (root / ".aiwf/docs").mkdir()
    probe = root / ".aiwf/docs/native-spelling"
    probe.mkdir()
    case_alias = probe.with_name("NATIVE-SPELLING").exists()
    docs = ".aiwf/docs"
    records = ".aiwf/docs/CLI_REFERENCE.md" if case == "installed_file" else ".aiwf/records"
    event = ".aiwf/docs/KNOWLEDGE/history/events.jsonl"
    if case == "installed_file":
        event = ".aiwf/events/events.jsonl"
    elif case == "installed_event":
        event = ".aiwf/docs/CLI_REFERENCE.md"
    elif case == "normalized":
        # The config grammar is ASCII. The installable source filename need
        # not be; Unicode's Kelvin sign normalizes to the ASCII letter K.
        package = tmp_path / "package"
        _copy_supported_install_set(REPO_ROOT, package)
        (package / ".aiwf/docs/\u212aELVIN.md").write_text("packaged guide\n")
        records = ".aiwf/docs/KELVIN.md"
        event = ".aiwf/events/events.jsonl"
        normalization_probe = root / ".aiwf/docs/\u212aELVIN-probe"
        normalization_probe.mkdir()
        case_alias = normalization_probe.with_name("KELVIN-probe").exists()
    (root / ".aiwf/config.yaml").write_text(
        f"aiwf_layout_version: 2\ndocs_root: {docs}\nrecord_root: {records}\nevent_log: {event}\n")
    before = _snapshot_tree(root)
    rc = ai_workflow.main(["--repo-root", str(root), "upgrade", mode, "--source", str(package), "--migrate-legacy-docs"])
    output = capsys.readouterr()
    rejected = case_alias and case != "healthy_alias"
    assert rc == (2 if rejected else 0), output
    if rejected or mode == "--dry-run":
        assert _snapshot_tree(root) == before
    else:
        history = root / docs / "knowledge/history"
        if case == "healthy_alias":
            assert (history / "archive.md").read_text() == "legacy archive\n"
        else:
            assert history.read_text() == "a legacy file\n"
        for args in (("query", "context"), ("new-task", "after_migration")):
            result = subprocess.run([str(root / "aiwf"), "--repo-root", str(root), *args], cwd=root,
                                    env={**os.environ, "AIWF_PYTHON": sys.executable, "PYTHONDONTWRITEBYTECODE": "1"},
                                    capture_output=True, text=True, timeout=30)
            assert result.returncode == 0, result.stdout + result.stderr
