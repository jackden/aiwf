import os

import pytest

from test_ai_workflow import REPO_ROOT, _seed_current_v2_repo, _snapshot_tree, ai_workflow


DATES = ("ai_20260610", "ai_20260611")
STAMP = "2026-06-12T01:02:03Z"


def _project(root):
    _seed_current_v2_repo(root)
    for date in DATES:
        legacy = root / "docs" / date
        legacy.mkdir()
        (legacy / "index.md").write_text(date)
    return ["--repo-root", str(root), "upgrade", "--source", str(REPO_ROOT), "--migrate-legacy-docs"]


def _interrupt(root, args, monkeypatch, stage):
    migration_paths = []
    writer = ai_workflow.destination_writer
    rename = os.rename

    def stop_write(path, *a, **kw):
        if path.name.endswith("_repo_boundary_relocation.md"):
            migration_paths.append(path)
            if stage == "migration_report":
                raise OSError("interrupted migration report")
        if stage == "upgrade_report" and path.name.endswith("_upgrade.md"):
            raise OSError("interrupted upgrade report")
        return writer(path, *a, **kw)

    def stop_rename(src, dst, *a, **kw):
        if src == stage:
            raise OSError("interrupted rename")
        return rename(src, dst, *a, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(ai_workflow, "_now_iso_timestamp", lambda: STAMP)
        patch.setattr(ai_workflow, "destination_writer", stop_write)
        patch.setattr(os, "rename", stop_rename)
        patch.setattr(os, "supports_dir_fd", os.supports_dir_fd | {stop_rename})
        assert ai_workflow.main([*args, "--apply"]) == 2
    pending, = (root / ".aiwf/migrations").glob("*_upgrade.pending")
    return pending, migration_paths


@pytest.mark.parametrize("stage", [*DATES, "migration_report", "upgrade_report"])
def test_retry_publishes_original_relocation_report(tmp_path, monkeypatch, capsys, stage):
    root = tmp_path
    args = _project(root)
    event = root / ".aiwf/events/events.jsonl"
    if event.exists():
        event.unlink()
    pending, attempted = _interrupt(root, args, monkeypatch, stage)
    report_stat = attempted[0].stat() if stage == "upgrade_report" else None
    before = _snapshot_tree(root)
    for flag in ("--check", "--dry-run"):
        assert ai_workflow.main([*args, flag]) == 0
        assert _snapshot_tree(root) == before
    assert ai_workflow.main([*args, "--apply"]) == 0
    reports = list(pending.parent.glob("*_repo_boundary_relocation.md"))
    assert len(reports) == 1
    report, = reports
    if attempted:
        assert report == attempted[0]
    if report_stat:
        assert os.path.samestat(report.stat(), report_stat)
    text = report.read_text()
    for date in DATES:
        assert f"- docs/{date} -> .aiwf/records/{date}\n" in text
        assert (root / ".aiwf/records" / date / "index.md").read_text() == date
    assert f"- generated_at: {STAMP}\n" in text
    assert "- records_moved: 2\n" in text
    assert "- event_log_action: created\n" in text
    assert pending.with_suffix(".md").read_text().endswith("- PASS\n")
    assert not pending.exists()
    complete = _snapshot_tree(root)
    capsys.readouterr()
    assert ai_workflow.main([*args, "--apply"]) == 0
    assert "AIWF-UPGRADE-NOOP" in capsys.readouterr().out
    assert _snapshot_tree(root) == complete


@pytest.mark.parametrize("change", ["conflicting_report", "lost_destination", "replaced_destination", "extra_move"])
def test_retry_rejects_conflicting_relocation_evidence(tmp_path, monkeypatch, change):
    args = _project(tmp_path)
    pending, (report,) = _interrupt(tmp_path, args, monkeypatch, "migration_report")
    if change == "conflicting_report":
        report.write_text("independent evidence\n")
    elif change in {"lost_destination", "replaced_destination"}:
        destination = tmp_path / ".aiwf/records" / DATES[0]
        destination.rename(tmp_path / "other-history")
        if change == "replaced_destination":
            destination.mkdir()
    else:
        (tmp_path / "docs/ai_20260615").mkdir()
    before = _snapshot_tree(tmp_path)
    for flag in ("--check", "--dry-run", "--apply"):
        assert ai_workflow.main([*args, flag]) == 2
        assert _snapshot_tree(tmp_path) == before
    assert pending.exists()


def test_original_intent_survives_multiple_interruptions(tmp_path, monkeypatch):
    args = _project(tmp_path)
    pending, _ = _interrupt(tmp_path, args, monkeypatch, DATES[-1])
    first_intent = pending.read_bytes()
    _, (expected,) = _interrupt(tmp_path, args, monkeypatch, "migration_report")
    assert pending.read_bytes() == first_intent
    _, (written,) = _interrupt(tmp_path, args, monkeypatch, "upgrade_report")
    assert written == expected
    report_bytes = written.read_bytes()
    assert pending.read_bytes() == first_intent
    assert ai_workflow.main([*args, "--apply"]) == 0
    assert not pending.exists()
    assert written.read_bytes() == report_bytes
    assert b"- records_moved: 2\n" in report_bytes


def test_upgrade_verifies_relocation_evidence_before_final_report(tmp_path, monkeypatch):
    args = _project(tmp_path)
    install = ai_workflow._copy_upgrade_artifacts
    reports = tmp_path / ".aiwf/migrations"

    def install_and_change_report(*args):
        install(*args)
        report, = reports.glob("*_repo_boundary_relocation.md")
        report.write_text("changed evidence\n")

    monkeypatch.setattr(ai_workflow, "_copy_upgrade_artifacts", install_and_change_report)
    assert ai_workflow.main([*args, "--apply"]) == 2
    assert len(list(reports.glob("*_upgrade.pending"))) == 1
    assert not list(reports.glob("*_upgrade.md"))


def test_migrate_option_and_repair_with_zero_moves_recovers_report(tmp_path, monkeypatch):
    _seed_current_v2_repo(tmp_path)
    (tmp_path / ".aiwf/docs/adoption_guide.md").write_text("old guide")
    args = ["--repo-root", str(tmp_path), "upgrade", "--source", str(REPO_ROOT), "--migrate-legacy-docs"]
    pending, (report,) = _interrupt(tmp_path, args, monkeypatch, "migration_report")
    assert ai_workflow.main([*args, "--apply"]) == 0
    assert not pending.exists()
    text = report.read_text()
    assert "- docs_moved: 0\n" in text and "- records_moved: 0\n" in text
    assert f"- generated_at: {STAMP}\n" in text


@pytest.mark.parametrize("migrating", [True, False])
def test_legacy_upgrade_intent_recovery(tmp_path, monkeypatch, capsys, migrating):
    _seed_current_v2_repo(tmp_path)
    (tmp_path / ".aiwf/docs/adoption_guide.md").write_text("old guide")
    args = ["--repo-root", str(tmp_path), "upgrade", "--source", str(REPO_ROOT)]
    if migrating:
        args.append("--migrate-legacy-docs")
    reports = []
    render = ai_workflow._upgrade_report_text

    def save_original(**kw):
        reports.append(render(**kw))
        return reports[-1]

    with monkeypatch.context() as patch:
        patch.setattr(ai_workflow, "_upgrade_report_text", save_original)
        pending, _ = _interrupt(tmp_path, args, monkeypatch, "migration_report" if migrating else "upgrade_report")
    signature = pending.read_text().splitlines()[0]
    pending.write_text(signature + "\n" + reports[0])
    before = _snapshot_tree(tmp_path)
    for flag in ("--check", "--dry-run", "--apply"):
        assert ai_workflow.main([*args, flag]) == (2 if migrating else 0)
        if migrating:
            output = capsys.readouterr()
            assert "pre-upgrade backup" in (output.out + output.err)
        if migrating or flag != "--apply":
            assert _snapshot_tree(tmp_path) == before
    assert pending.exists() == migrating


@pytest.mark.parametrize("endpoint", ["pending", "relocation_report", "upgrade_report"])
def test_retry_preserves_configured_event_log_at_report_endpoint(tmp_path, monkeypatch, endpoint):
    args = _project(tmp_path)
    pending, (migration,) = _interrupt(tmp_path, args, monkeypatch, "migration_report")
    path = {"pending": pending, "relocation_report": migration, "upgrade_report": pending.with_suffix(".md")}[endpoint]
    config = tmp_path / ".aiwf/config.yaml"
    config.write_text(config.read_text().replace(".aiwf/events/events.jsonl", path.relative_to(tmp_path).as_posix()))
    before = _snapshot_tree(tmp_path)
    for flag in ("--check", "--dry-run", "--apply"):
        assert ai_workflow.main([*args, flag]) == 2
        assert _snapshot_tree(tmp_path) == before


def test_migration_option_without_work_keeps_genuine_noop(tmp_path, capsys):
    _seed_current_v2_repo(tmp_path)
    before = _snapshot_tree(tmp_path)
    assert ai_workflow.main(["--repo-root", str(tmp_path), "upgrade", "--source", str(REPO_ROOT),
                             "--migrate-legacy-docs", "--apply"]) == 0
    assert "AIWF-UPGRADE-NOOP" in capsys.readouterr().out
    assert _snapshot_tree(tmp_path) == before
