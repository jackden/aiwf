"""Run migration plan regressions on disposable Linux ext4 Docker volumes.

Run with python3 tests/integration/linux_maintenance_plan.py --image python:3.11-slim.
Each apply starts on a separate project. The image must already be present.
"""

import argparse
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from linux_relocation_mounts import DATE, mount_identity, snapshot, stage_package


PKG = Path("/pkg")
LEAF = Path(".aiwf/docs/agent_rules/00_index.md")
HISTORY = Path(DATE) / "005_existing/task.md"
PENDING = Path(".aiwf/migrations/fixture_upgrade.pending")
HISTORY_BYTES = b"preserve this historical task\n"
MIGRATIONS = {
    "alias_attachment": 2,
    "bound_source": 0,
    "off_alias_descendant": 0,
    "active_records_mount": 2,
    "projected_mount": 2,
    "knowledge_archive": 0,
    "separate_case": 0,
    "noexec_root": 0,
    "noexec_archive": 0,
}
UPGRADES = {
    "remapped_file": 2,
    "v1_config": 2,
    "docs_repair": 2,
    "launcher_repair": 0,
    "no_op": 0,
    "retry_cleanup": 2,
    "retry_report": 0,
    "noexec_missing_launcher": 2,
}
BLOCKED_PATHS = {
    "alias_attachment": DATE,
    "active_records_mount": ".aiwf/records",
    "projected_mount": "knowledge/records",
    "remapped_file": "agent_rules/00_index.md",
    "v1_config": ".aiwf/config.yaml",
    "docs_repair": LEAF.as_posix(),
    "retry_cleanup": PENDING.name,
    "noexec_root": "mounted noexec",
    "noexec_missing_launcher": "mounted noexec",
}


def scenarios():
    for case in MIGRATIONS:
        for command in ("relocate", "upgrade"):
            yield case, command
    for case in UPGRADES:
        yield case, "upgrade"


def seed_pending(root):
    # Leave a genuine pending intent by interrupting the final report write.
    from unittest.mock import patch
    sys.path.insert(0, str(PKG / ".aiwf/bin"))
    import ai_workflow

    (root / ".aiwf/docs/adoption_guide.md").write_text("previous version\n")
    write = ai_workflow.destination_writer

    def fail_final_report(path, *args, **kwargs):
        if path.name.endswith("_upgrade.md"):
            raise OSError("fixture: interrupted report commit")
        return write(path, *args, **kwargs)

    with patch.object(ai_workflow, "destination_writer", fail_final_report):
        assert ai_workflow.main(["--repo-root", str(root), "upgrade", "--apply", "--source", str(PKG)]) == 2
    pending, = (root / ".aiwf/migrations").glob("*_upgrade.pending")
    pending.rename(root / PENDING)


def seed():
    storage = Path("/data/storage")
    storage.mkdir()
    (storage / "task.md").write_bytes(HISTORY_BYTES)
    for case, command in scenarios():
        root = Path("/data") / f"{case}-{command}"
        shutil.copytree(PKG, root)
        for name in ("records", "events", "migrations"):
            (root / ".aiwf" / name).mkdir()
        (root / ".aiwf/events/events.jsonl").touch()
        if case in MIGRATIONS or case in {"remapped_file", "v1_config"}:
            (root / "docs" / HISTORY.parent).mkdir(parents=True)
            (root / "docs" / HISTORY).write_bytes(HISTORY_BYTES)
            (root / "docs/knowledge").mkdir()
            (root / "docs/knowledge/archive").mkdir()
        if case == "projected_mount":
            config = root / ".aiwf/config.yaml"
            config.write_text(config.read_text().replace(".aiwf/records", ".aiwf/docs/knowledge/records"))
            (root / "docs/knowledge/records").mkdir()
        elif case == "remapped_file":
            (root / ".aiwf/docs/agent_rules").rename(root / "docs/agent_rules")
        elif case == "separate_case":
            config = root / ".aiwf/config.yaml"
            config.write_text(config.read_text().replace(".aiwf/events/events.jsonl",
                                                          ".aiwf/docs/KNOWLEDGE/history/events.jsonl"))
            (root / "docs/knowledge/history").write_text("a legacy file\n")
        elif case == "docs_repair":
            (root / ".aiwf/docs/adoption_guide.md").write_text("outdated\n")
        elif case == "launcher_repair":
            (root / "aiwf").chmod(0o644)
        elif case == "noexec_missing_launcher":
            (root / "aiwf").unlink()
        elif case.startswith("retry_"):
            seed_pending(root)


def extra_mounts(case, prefix, mount, shared):
    def subpath(source, destination):
        return ["--mount", f"{mount},volume-subpath={source},dst={destination}"]

    def file(source, destination):
        return ["--mount", f"type=bind,src={source},dst=/target/{destination}"]

    if case == "alias_attachment":
        # Different FSROOT spellings: the alias exposes only the docs subdirectory.
        return [*subpath(prefix + "/docs", "/alias"), "--tmpfs", f"/alias/{DATE}:rw,noexec"]
    if case == "bound_source":
        return subpath(f"{prefix}/docs/{DATE}", "/other")
    if case == "off_alias_descendant":
        return [*subpath(prefix + "/docs", "/alias"), "--tmpfs", f"/alias/{HISTORY.parent}:rw,noexec"]
    if case == "active_records_mount":
        return subpath("storage", f"/target/docs/{HISTORY.parent}")
    if case == "projected_mount":
        return subpath("storage", "/target/docs/knowledge/records")
    if case == "knowledge_archive":
        return subpath("storage", "/target/docs/knowledge/archive")
    if case == "noexec_archive":
        return ["--tmpfs", "/target/docs/knowledge/archive:rw,noexec"]
    if case in {"noexec_root", "noexec_missing_launcher"}:
        return ["--tmpfs", "/noexec:rw,noexec"]
    if case == "remapped_file":
        return file(shared / "index.md", "docs/agent_rules/00_index.md")
    if case == "v1_config":
        return file(shared / "v1.yaml", ".aiwf/config.yaml")
    if case in {"docs_repair", "launcher_repair", "no_op"}:
        return file(shared / "index.md", LEAF)
    if case == "retry_cleanup":
        return [*subpath(prefix, "/alias"), "--mount",
                f"type=bind,src={shared}/cover.md,dst=/alias/{PENDING}"]
    return []


def cli(launcher, root, *args):
    return subprocess.run(
        [*launcher, "--repo-root", str(root), *args], capture_output=True, text=True, timeout=45,
        env={**os.environ, "AIWF_PYTHON": sys.executable, "PYTHONDONTWRITEBYTECODE": "1"},
    )


def successful_workflow(root, launcher):
    assert (root / ".aiwf/records" / HISTORY).read_bytes() == HISTORY_BYTES
    assert not (root / "docs" / HISTORY).exists()
    for args in (("query", "context"), ("new-task", "after_migration")):
        result = cli(launcher, root, *args)
        assert result.returncode == 0, (args, result.stdout, result.stderr)


def verify(case, command):
    root = Path("/target")
    repo_id = mount_identity(root)[1]
    assert any(row.startswith(repo_id + " ") and " - ext4 " in row
               for row in Path("/proc/self/mountinfo").read_text().splitlines())
    expected = (MIGRATIONS | UPGRADES)[case]
    launcher = [root / "aiwf"]
    if case in {"noexec_root", "noexec_missing_launcher"}:
        root = Path("/noexec/project")
        shutil.copytree("/target", root)
        assert os.statvfs(root).f_flag & os.ST_NOEXEC
        assert not os.statvfs(PKG).f_flag & os.ST_NOEXEC
        assert (root / "aiwf").exists() == (case == "noexec_root")
        assert not os.access(root / "aiwf", os.X_OK)
        expected = 2 if command == "upgrade" else 0
        # Verify the relocated records with the installed Runtime on the noexec mount.
        launcher = [sys.executable, "-B", root / ".aiwf/bin/ai_workflow.py"]
    if case == "noexec_archive":
        archive = root / "docs/knowledge/archive"
        assert os.statvfs(archive).f_flag & os.ST_NOEXEC
        assert not os.statvfs(root).f_flag & os.ST_NOEXEC
        (archive / "task.md").write_bytes(HISTORY_BYTES)
    flags = ["--legacy-docs"] if command == "relocate" else ["--source", str(PKG)]
    if command == "upgrade" and (case in MIGRATIONS or case in {"remapped_file", "v1_config"}):
        flags.append("--migrate-legacy-docs")
    before = snapshot(root)
    results = []
    modes = ("--check", "--dry-run", "--apply") if command == "upgrade" else ("--dry-run", "--apply")
    for mode in modes:
        response = cli([PKG / "aiwf"], root, command, *flags, mode)
        changed = snapshot(root) != before
        changes_allowed = expected == 0 and mode == "--apply" and case != "no_op"
        output = response.stdout + response.stderr
        passed = response.returncode == expected and (changes_allowed or not changed) and "Traceback" not in output
        if expected == 2:
            passed = passed and "ERROR" in output and BLOCKED_PATHS[case] in output
            if case in {"noexec_root", "noexec_missing_launcher"}:
                diagnostic = next((line for line in output.splitlines() if line.startswith("[ERROR]")), "")
                passed = passed and "aiwf" in diagnostic and "mounted noexec" in diagnostic
                pending = list((root / ".aiwf/migrations").glob("*_upgrade.pending"))
                print(f"  pending={len(pending)} historical_source={(root / 'docs' / HISTORY).exists()} "
                      f"historical_destination={(root / '.aiwf/records' / HISTORY).exists()} "
                      f"error={diagnostic!r}", flush=True)
        if case == "no_op" and mode == "--apply":
            passed = passed and "AIWF-UPGRADE-NOOP" in output
        print(f"{'PASS' if passed else 'FAIL'} {case} {command} {mode}: rc={response.returncode} "
              f"tree_changed={changed}", flush=True)
        if not passed:
            print(output.rstrip().splitlines()[-1:] or ["<empty output>"], flush=True)
        results.append(passed)
    if all(results) and expected == 0:
        if case in MIGRATIONS:
            successful_workflow(root, launcher)
            if case in {"knowledge_archive", "noexec_archive"}:
                assert (root / ".aiwf/docs/knowledge/archive/task.md").read_bytes() == HISTORY_BYTES
        elif case == "launcher_repair":
            assert os.access(root / "aiwf", os.X_OK)
        elif case == "retry_report":
            assert not (root / PENDING).exists()
            assert (root / PENDING.with_suffix(".md")).read_bytes().endswith(b"- PASS\n")
    return all(results)


def main(image, source):
    with tempfile.TemporaryDirectory(prefix="aiwf-maintenance-plan-") as directory:
        shared = Path(directory)
        package = shared / "package"
        stage_package(package, source)
        shutil.copyfile(package / LEAF, shared / "index.md")
        (shared / "v1.yaml").write_text("layout:\n  records_root: docs\n")
        (shared / "cover.md").touch()
        for module in ("ai_workflow.py", "lib/workflow_lock.py", "safe_paths.py"):
            digest = hashlib.sha256((package / ".aiwf/bin" / module).read_bytes()).hexdigest()
            print(f"{module} SHA-256 {digest}", flush=True)
        harness = Path(__file__).resolve().parent
        base = ["docker", "run", "--rm", "--pull=never", "--read-only", "--cap-drop=ALL", "--network=none",
                "--security-opt=no-new-privileges", "--mount", f"type=bind,src={package},dst=/pkg,readonly",
                "--mount", f"type=bind,src={harness},dst=/fixture,readonly"]
        child = [image, "python3", "-B", "/fixture/linux_maintenance_plan.py"]
        volume = subprocess.check_output(["docker", "volume", "create"], text=True).strip()
        mount = f"type=volume,src={volume},volume-nocopy"
        failed = []
        try:
            subprocess.run([*base, "--mount", f"{mount},dst=/data", *child, "--seed"], check=True)
            for case, command in scenarios():
                prefix = f"{case}-{command}"
                args = [*base, "--mount", f"{mount},volume-subpath={prefix},dst=/target",
                        *extra_mounts(case, prefix, mount, shared), *child, "--verify", case, command]
                if subprocess.run(args).returncode:
                    failed.append(prefix)
        finally:
            subprocess.run(["docker", "volume", "rm", volume], check=True, stdout=subprocess.DEVNULL)
        print("Failing scenarios:", ", ".join(failed) if failed else "none")
        return not failed


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", default="python:3.11-slim")
    parser.add_argument("--source", type=Path, help="test a previously preserved source package")
    parser.add_argument("--seed", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--verify", nargs=2, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not __debug__:
        parser.error("run with assertions enabled")
    if args.seed:
        seed()
    elif args.verify:
        sys.exit(0 if verify(*args.verify) else 1)
    else:
        sys.exit(0 if main(args.image, args.source) else 1)
